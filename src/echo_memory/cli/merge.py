"""echo-memory merge: fold one node into another, once they are confirmed to be
one entity.

`unmerge` exists because a bad merge left an alias behind. This is the other
direction and the one with no tool at all until now: the review queue can say
"these two are the same entity" and nothing could act on it, so a confirmed
duplicate stayed two nodes and the graph kept a split entity that every later
mention had to pick between.

Apache AGE cannot move a relationship's endpoints, so each fact is recreated
against the surviving node by UPDATE, keeping its id. That used to be the
hard part: a Cypher relationship's endpoints are not assignable, so each fact
had to be recreated and the original deleted, which changed the id that
`fact_embedding`, `fact_attestation` and `audit_entry.affected_edge_ids` all
point at. On a real table the endpoints are columns. Everything still happens
in one transaction, now because a half-merged entity is worse than an
unmerged one rather than because an id is in flight.

Deliberately not automatic. It runs on two ids a human has confirmed, because
the calibration says name similarity cannot make this call - confirmed-same and
confirmed-distinct pairs overlap across the whole usable range - and merging is
the direction that loses information.

Everything here reads and writes `public.graph_node` and `public.graph_edge`.
It was the last of the engine to move, because every statement is part of a
read-modify-write - it reads ids or values out of the graph and writes them
back in the same transaction - and while AGE was still the system of record a
read from the mirror feeding a write to AGE would have acted on whatever the
mirror last saw. There is one copy now, so the rule that kept this here has
nothing left to arbitrate. The rule itself is worth keeping: a
read-modify-write reads the half it writes.
"""

from __future__ import annotations

import time

from echo_memory.graph import cardinality, relation_alias
from echo_memory.graph import epoch as graph_epoch
from echo_memory.infra.graphlock import require_transaction

# Property names are interpolated into Cypher, so they are checked rather than
# trusted. Every key this project writes is a plain identifier.


class MergeError(Exception):
    pass


def _identity(conn, group_id: str, node_id: str) -> tuple[str, list[str]] | None:
    # FOR UPDATE below locks the row for the rest of the caller's
    # transaction, so there had better be one.
    require_transaction(conn, "merge._identity")
    try:
        wanted = int(node_id)
    except (TypeError, ValueError):
        return None
    row = conn.execute(
        """SELECT name, aliases FROM public.graph_node
            WHERE node_id = %s::bigint AND group_id = %s
            FOR UPDATE""",
        (wanted, group_id),
    ).fetchone()
    if row is None:
        return None
    return row[0], list(row[1])


#: Why a merge retired a fact. Two reasons, and the audit row says which.
IDENTICAL = "identical"
SINGLE_VALUED = "single_valued"


def _retire_collisions(
    conn, group_id: str, now: int, *, keep_id: int, drop_id: int | None = None,
    single_valued: frozenset[str] = frozenset(),
    alias_map: dict[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    """Retire the older of any live edges a merge has made rivals.

    Returns `(edge_id, fact_text, reason)` for each one retired.

    Two ways a merge produces rivals, and the second is the newer.

    IDENTICAL. Two live edges of one kind between the same two nodes, which
    `graph_edge_active_uniq` refuses; the rest of this docstring is about
    that case and predates the other.

    SINGLE_VALUED. The survivor and the dropped node each hold a live value
    of a relation this scope declared single-valued (`graph/cardinality.py`):
    Alice employed_by Globex, "Alice S." employed_by Acme. The targets
    differ, so the unique index has no objection and the merged entity would
    hold two employers - the state a `single` declaration is refused over,
    reached through the one operation that moves edges without going through
    `write_episode`. For such a relation the key drops the target, so the
    two meet in one group and the same rule picks between them: the newer by
    `t_valid` survives, ties broken on edge id. That is the write path's
    rule, valid time rather than arrival order, applied to two facts that
    only became rivals now.

    Through aliases (`graph/relation_alias.py`): a value under an alias and
    a value under its canonical are two values of one slot, so for a
    single-valued slot the key carries the canonical name, not the name each
    fact was written with.

    Only on the surviving node's outgoing edges. Grouping the whole scope
    without the target would also retire a second live value on some
    unrelated subject, if one existed, under an audit row blaming a merge
    that never touched it.

    `graph_edge_active_uniq` is UNIQUE (group_id, start_id, end_id,
    relation_type) WHERE t_invalid IS NULL: at most one live edge of a kind
    between two nodes. AGE has no such index, so merging B into A when both
    held a live edge of the same type to the same node C produced two
    identical live edges and nothing complained. The relational graph does
    complain, and this is where that is resolved rather than at the point the
    mirror refuses it.

    The rule is supersession, because that is what retiring a claim without
    deleting it already means everywhere else here, and refusing the merge
    would strand the user with no remedy. The survivor is the newer by
    `t_valid`, ties broken on edge id so the choice is deterministic rather
    than whatever order the rows arrived in.

    The instant is the merge's own wall clock, NOT the survivor's `t_valid`,
    and that is the part worth not getting wrong. `t_invalid = t_valid`
    produces a zero-width interval, and the live clause then excludes the edge
    at EVERY instant - `t_valid <= as_of` fails below it and `t_invalid >
    as_of` fails at and above it - so the fact does not retire, it becomes
    retroactively invisible. Using the survivor's `t_valid` also asserts the
    fact stopped being true at a moment nobody decided anything, changing what
    an as-of read returns for a moment already recorded in
    `read_event.returned_fact_ids`.

    Attestation is unaffected: `canonical()` excludes `t_invalid` precisely so
    supersession cannot fail verification, and `entity_resolved` is already in
    `REWRITES_A_FACT`.
    """
    rows = conn.execute(
        """SELECT edge_id, start_id, end_id, relation_type, t_valid, fact
             FROM public.graph_edge
            WHERE group_id = %s AND t_invalid IS NULL""",
        (group_id,),
    ).fetchall()

    def after(node_id: int) -> int:
        """Where this endpoint will point once the merge has run."""
        return keep_id if drop_id is not None and node_id == drop_id else node_id

    by_key: dict[tuple[int, int | None, str], list[tuple[int, int, str]]] = {}
    for edge_id, start, end, rel, t_valid, fact_text in rows:
        # The value is the target, so for a single-valued relation on the
        # merged entity the target is left out of the key. `None` cannot
        # collide with a node id.
        slot = (alias_map or {}).get(rel, rel)
        merged_value = slot in single_valued and after(start) == keep_id
        key = (
            after(start),
            None if merged_value else after(end),
            slot if merged_value else rel,
        )
        by_key.setdefault(key, []).append((t_valid, edge_id, fact_text))

    retired: list[tuple[str, str, str]] = []
    for key, members in by_key.items():
        if len(members) < 2:
            continue
        # Newest first; the head survives and everything behind it retires.
        members.sort(reverse=True)
        for position, (t_valid, edge_id, fact_text) in enumerate(members[1:]):
            # Strictly after the edge's own t_valid, never equal to it.
            #
            # The wall clock alone is not enough: `t_valid` is second
            # granularity, so two facts written and merged inside one second
            # give `t_invalid == t_valid`, and the live clause then excludes
            # the edge at EVERY instant - `t_valid <= as_of` fails below it,
            # `t_invalid > as_of` fails at and above it. The fact would not
            # retire, it would vanish from every as-of read ever taken. Found
            # by a test rather than by reading, because at human speed the
            # clock usually hides it.
            instant = max(now, t_valid + 1)
            if key[1] is None:
                # A single-valued relation, and a different rule, because
                # the two cases are different claims.
                #
                # Two IDENTICAL facts say the same thing, and nobody decided
                # either stopped being true before the merge found them: the
                # paragraph above is about that, and `now` is right for it.
                #
                # Two VALUES of a single-valued relation are a history. The
                # newer one says when it became true, and that is when the
                # older one stopped: Acme from January, Globex from June,
                # is Acme until June, whenever the merge happened to run.
                # Closing the loser at `now` instead leaves both true from
                # June until today, and every as-of read in that stretch
                # returns two values of a relation declared to hold one -
                # which is the state this function exists to prevent, moved
                # into the past where the current-value tests cannot see it.
                #
                # So it closes where the next newer value began. `members`
                # is newest first, and `position` indexes `members[1:]`, so
                # `members[position]` is the one just ahead of this one:
                # with three values each closes at its own successor rather
                # than all of them at the winner. Still never at its own
                # `t_valid`; when two tie, the older gets one second.
                #
                # That instant can be far in the past, so it may be before a
                # reader's `as_of` has already been answered and recorded.
                # That is accepted here and not above because here the
                # merge is not inventing a moment: both facts carried it.
                instant = max(members[position][0], t_valid + 1)
            # Both times, not just one. `t_invalid` says the world stopped
            # matching the fact; `t_expired` says this store stopped asserting
            # it, and this store stopped asserting it NOW - when the merge ran
            # - whatever instant the valid window had to be clamped to. A
            # retirement that moved only the valid window would leave
            # `t_expired` NULL, and every `known_at` read would go on
            # returning the retired duplicate as currently asserted, for ever.
            conn.execute(
                """UPDATE public.graph_edge
                      SET t_invalid = %s, t_expired = %s
                    WHERE edge_id = %s""",
                (instant, now, edge_id),
            )
            retired.append(
                (str(edge_id), fact_text, IDENTICAL if key[1] is not None else SINGLE_VALUED)
            )
    return retired


def merge(conn, group_id: str, session_id: str, keep_id: str, drop_id: str) -> dict:
    """Move everything from drop_id onto keep_id and delete drop_id."""
    if str(keep_id) == str(drop_id):
        raise MergeError("a node cannot be merged into itself")

    # One transaction, and it is not decoration.
    #
    # `infra/db.connect` opens the connection with autocommit=True, so without
    # this every statement below commits on its own. Two consequences, both
    # real and both predating the move off AGE:
    #
    #   - `pg_advisory_xact_lock` is TRANSACTION scoped. On an autocommit
    #     connection it is taken and released by its own statement, so the
    #     lock this function appears to hold is a no-op. A test that holds the
    #     key from another connection and expects the merge to block is what
    #     found it; a test that looked for the call would not have.
    #   - A failure part way through leaves a half-merged entity: collisions
    #     retired, some facts repointed, the alias list not updated, the node
    #     deleted or not. This module's own docstring has claimed "everything
    #     happens in one transaction" throughout, and it was not true.
    with conn.transaction():
        # The same lock `write_episode` takes, with the same key, and it has
        # to be the FIRST thing this transaction blocks on.
        #
        # merge.py took no lock at all until recently. That was survivable
        # while AGE permitted two live edges of one kind between one pair: a
        # merge racing a write produced a duplicate nobody noticed.
        # `graph_edge_active_uniq` turns the same race into a unique
        # violation, which is louder but is still a user losing their merge
        # to a write that landed mid-way.
        #
        # ORDER, not just presence. `_identity` below reads each node FOR
        # UPDATE, and the first version of this took those two row locks
        # first and the advisory lock after. `write_episode` does the
        # opposite - advisory lock as its transaction's first statement,
        # then `_append_alias` UPDATEs a graph_node row - so merge held a
        # row and waited for the advisory lock while a writer held the
        # advisory lock and waited for that row. A cycle, broken by Postgres
        # after deadlock_timeout by aborting one side, which may be the
        # customer's write rather than the operator's merge. Reachable in
        # the ordinary shape: an MCP server writing while somebody merges.
        #
        # Taking it first also serialises two merges in one scope, so the
        # ABBA between merge(A,B) and merge(B,A) cannot form either.
        #
        # The rule was stated in graphlock's docstring, in the section
        # deleted with the graph-wide gate: the lock has to be the first
        # statement in the transaction, or two holders can each wait for the
        # other's. Restated here because this is now the only place it is
        # load-bearing.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{group_id}",)
        )

        # Now the row locks, under the advisory lock. `_identity` reads each
        # node FOR UPDATE because the alias list it returns is
        # read-modify-written at the end of this function.
        keep = _identity(conn, group_id, keep_id)
        drop = _identity(conn, group_id, drop_id)
        if keep is None:
            raise MergeError(f"node {keep_id} is not a node in this scope")
        if drop is None:
            raise MergeError(f"node {drop_id} is not a node in this scope")

        keep_name, keep_aliases = keep
        drop_name, drop_aliases = drop

        # The same lock `write_episode` takes, with the same key.
        #
        # merge.py took none at all. That was survivable while AGE permitted two
        # live edges of one kind between one pair: a merge racing a write
        # produced a duplicate nobody noticed. `graph_edge_active_uniq` turns the
        # same race into a unique violation, which is louder but is still a user
        # losing their merge to a write that happened to land mid-way. The lock
        # is transaction-scoped, so it is released when the caller's transaction
        # ends whether it commits or not.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{group_id}",)
        )

        # Collisions first, before anything is repointed.
        #
        # `graph_edge_active_uniq` is UNIQUE (group_id, start_id, end_id,
        # relation_type) WHERE t_invalid IS NULL. Merging B into A when both hold
        # a live edge of the same kind to C makes two rows identical under that
        # key, and the UPDATE below would be refused mid-statement. AGE had no
        # such index, so this used to be cleaned up afterwards; on a real table
        # it has to happen first, and `_retire_collisions` is told the merge that
        # is about to run so it can key on where each endpoint WILL point.
        now = int(time.time())
        retired = _retire_collisions(
            conn, group_id, now, keep_id=int(keep_id), drop_id=int(drop_id),
            # Read under the advisory lock above, which `cardinality.declare`
            # also takes, so a declaration cannot land between this read and
            # the repointing below.
            single_valued=cardinality.single_relations(conn, group_id),
            alias_map=relation_alias.aliases(conn, group_id),
        )
        # One audit row per fact this retired, and NOT folded into the single
        # `entity_resolved` entry below. A fact retired by a merge is a
        # supersession, and the log is the one place somebody looks for one; a
        # merge that silently retired a claim and recorded only "entities merged"
        # would leave the fact's disappearance unexplained in the only record
        # that could explain it. `attestation._explain` reads these.
        for edge_id, text, reason in retired:
            why = (
                "another live fact of the same kind already joined these entities"
                if reason == IDENTICAL
                else "the merged entity held a newer value of a relation "
                     "declared single-valued in this scope"
            )
            conn.execute(
                """INSERT INTO public.audit_entry
                       (group_id, session_id, mutation_type, affected_edge_ids,
                        before_fact, summary)
                   VALUES (%s, %s, 'fact_superseded', %s::text[]::bigint[], %s, %s)""",
                (
                    group_id, session_id, [edge_id], text,
                    f"retired by the merge of {drop_name!r} into {keep_name!r}: {why}",
                ),
            )

        # The facts move by UPDATE, not by being recreated.
        #
        # This is the part AGE made hard and the tables make trivial. A Cypher
        # relationship's endpoints are not assignable, so a merge used to read
        # every fact touching the dropped node, CREATE a copy against the
        # survivor with the property map spelled out key by key, move
        # `fact_embedding` across to the new id, and DELETE the original. The
        # module docstring called that "the whole reason this is delicate".
        #
        # Three defects went with it, none of them intended and all of them
        # consequences of the id changing:
        #
        #   - `fact_attestation` is keyed by edge id, so every moved fact left a
        #     digest pointing at a deleted edge. `attestation.report` called that
        #     VANISHED - a finding meaning "a fact is gone and no erasure
        #     accounts for it" - and the replacement arrived unattested.
        #   - `audit_entry.affected_edge_ids` from before the merge named an id
        #     nothing could resolve.
        #   - the property map was rebuilt from whatever keys the original
        #     carried, guarded by a regex, and a key the regex refused failed the
        #     whole merge.
        #
        # Repointing keeps the id, so the digest still names the fact, the audit
        # trail still resolves, and the properties are not touched at all.
        # Attestation reports the fact as altered - the endpoint names are
        # covered and they really did change - with `entity_resolved` already in
        # REWRITES_A_FACT to explain it. That is the honest answer, and the one
        # the old path could not give.
        moved_rows = conn.execute(
            """UPDATE public.graph_edge
                  SET start_id = CASE WHEN start_id = %(drop)s
                                      THEN %(keep)s ELSE start_id END,
                      end_id   = CASE WHEN end_id = %(drop)s
                                      THEN %(keep)s ELSE end_id END
                WHERE group_id = %(gid)s
                  AND (start_id = %(drop)s OR end_id = %(drop)s)
            RETURNING edge_id::text""",
            {"drop": int(drop_id), "keep": int(keep_id), "gid": group_id},
        ).fetchall()
        moved = len(moved_rows)

        # The dropped name becomes an alias, because a mention of it must resolve
        # to the survivor from now on - that is what makes this a merge rather than
        # a deletion with extra steps.
        aliases = list(dict.fromkeys([*keep_aliases, keep_name, drop_name, *drop_aliases]))
        conn.execute(
            """UPDATE public.graph_node SET aliases = %s::text[]
                WHERE node_id = %s::bigint AND group_id = %s""",
            (aliases, int(keep_id), group_id),
        )

        conn.execute(
            "DELETE FROM public.node_embedding WHERE node_id = %s", (int(drop_id),)
        )
        # Read back before deleting, because a node still referenced by an edge
        # leaves `graph_build` projecting a CSR over a dangling endpoint, which it
        # refuses rather than inventing a node. The UPDATE above should have moved
        # every one; this is the assertion that it did.
        left = conn.execute(
            """SELECT count(*) FROM public.graph_edge
                WHERE start_id = %s OR end_id = %s""",
            (int(drop_id), int(drop_id)),
        ).fetchone()[0]
        if left:
            raise MergeError(
                f"{left} fact(s) still point at node {drop_id} after the merge; "
                f"refusing to delete it"
            )
        conn.execute(
            "DELETE FROM public.graph_node WHERE node_id = %s::bigint AND group_id = %s",
            (int(drop_id), group_id),
        )

        graph_epoch.bump_epoch(conn, group_id)

        conn.execute(
            """INSERT INTO public.audit_entry
                   (group_id, session_id, mutation_type, affected_node_id, summary,
                    resolution_detail)
               VALUES (%s, %s, 'entity_resolved', %s::bigint, %s, %s)""",
            (
                group_id, session_id, str(keep_id),
                f"merged {drop_name!r} into {keep_name!r}",
                f"{moved} fact(s) moved; {drop_name!r} kept as an alias",
            ),
        )
        return {
            "kept": keep_name, "dropped": drop_name,
            "facts_moved": moved, "aliases": aliases,
    }


def run(args, config, conn) -> int:
    group_id = config.group_id(args.scope)
    try:
        result = merge(conn, group_id, args.session_id or "cli", args.into, getattr(args, "from"))
    except MergeError as e:
        print(f"error: {e}")
        return 1
    print(
        f"Merged {result['dropped']!r} into {result['kept']!r}: "
        f"{result['facts_moved']} fact(s) moved, "
        f"{len(result['aliases'])} alias(es) on the survivor."
    )
    return 0
