"""echo-memory merge: fold one node into another, once they are confirmed to be
one entity.

`unmerge` exists because a bad merge left an alias behind. This is the other
direction and the one with no tool at all until now: the review queue can say
"these two are the same entity" and nothing could act on it, so a confirmed
duplicate stayed two nodes and the graph kept a split entity that every later
mention had to pick between.

Apache AGE cannot move a relationship's endpoints, so each fact is recreated
against the surviving node and the original deleted. That is the whole reason
this is delicate: an edge's id changes, and `fact_embedding` is keyed by edge
id, so the vector has to move with it or the fact silently drops out of
retrieval while still existing in the graph. Everything happens in one
transaction for that reason.

Deliberately not automatic. It runs on two ids a human has confirmed, because
the calibration says name similarity cannot make this call - confirmed-same and
confirmed-distinct pairs overlap across the whole usable range - and merging is
the direction that loses information.

Still on AGE, reads and writes both, and that pairing is the reason. Every
statement here is part of a read-modify-write: it reads ids or values out of
the graph and writes them back in the same transaction. A read from
`public.graph_edge` feeding a write to AGE would act on whatever the mirror
last saw, so anything written to AGE since the last reconcile would be
decided against stale input. A read-modify-write reads the half it writes.
These move when the writes do, in the change that drops the extension. See
`exchange/importer._record_origin` for the same note at the smallest case.
"""

from __future__ import annotations

import json
import re
import time

from echo_memory.graph import mirror
from echo_memory.infra.db import GRAPH_NAME as GRAPH

# Property names are interpolated into Cypher, so they are checked rather than
# trusted. Every key this project writes is a plain identifier.
_SAFE_KEY = re.compile(r"[a-z_][a-z0-9_]*")


class MergeError(Exception):
    pass


def _identity(conn, group_id: str, node_id: str) -> tuple[str, list[str]] | None:
    try:
        wanted = int(node_id)
    except (TypeError, ValueError):
        return None
    row = conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH (n:Node) WHERE id(n) = $nid AND n.group_id = $gid
            RETURN n.name, n.aliases
        $$, %s) AS (name agtype, aliases agtype)""",
        (json.dumps({"nid": wanted, "gid": group_id}),),
    ).fetchone()
    if row is None:
        return None
    aliases = json.loads(str(row[1])) if row[1] is not None else []
    return str(row[0]).strip('"'), [str(a) for a in aliases or []]


def _facts_touching(conn, node_id: str) -> list[dict]:
    """Every fact with this node at either end, with its properties and the
    other endpoint, so each can be recreated exactly."""
    rows = conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH (a)-[e:FACT]->(b)
            WHERE id(a) = $nid OR id(b) = $nid
            RETURN id(e), id(a), id(b), properties(e)
        $$, %s) AS (eid agtype, aid agtype, bid agtype, props agtype)""",
        (json.dumps({"nid": int(node_id)}),),
    ).fetchall()
    out = []
    for eid, aid, bid, props in rows:
        text = str(props)
        # agtype appends a type suffix on composite values.
        for suffix in ("::edge", "::vertex", "::path"):
            text = text.removesuffix(suffix)
        out.append({
            "edge_id": str(eid), "source": str(aid), "target": str(bid),
            "properties": json.loads(text),
        })
    return out



def _retire_collisions(conn, group_id: str, now: int) -> list[str]:
    """Retire the older of any two live edges a merge has made identical.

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
        f"""SELECT e.id::text,
                   e.start_id::text,
                   e.end_id::text,
                   COALESCE(e.properties OPERATOR(ag_catalog.->>)
                            '"relation_type"'::ag_catalog.agtype, 'relates_to'),
                   COALESCE((e.properties OPERATOR(ag_catalog.->>)
                            '"t_valid"'::ag_catalog.agtype)::bigint, 0)
              FROM {GRAPH}."FACT" e
             WHERE e.properties OPERATOR(ag_catalog.->>)
                   '"group_id"'::ag_catalog.agtype = %s
               AND e.properties OPERATOR(ag_catalog.->>)
                   '"t_invalid"'::ag_catalog.agtype IS NULL""",
        (group_id,),
    ).fetchall()

    by_key: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    for edge_id, start, end, rel, t_valid in rows:
        by_key.setdefault((start, end, rel), []).append((int(t_valid), int(edge_id)))

    retired: list[str] = []
    for members in by_key.values():
        if len(members) < 2:
            continue
        # Newest first; the head survives and everything behind it retires.
        members.sort(reverse=True)
        for t_valid, edge_id in members[1:]:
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
            conn.execute(
                f"""SELECT * FROM cypher('{GRAPH}', $$
                    MATCH ()-[e:FACT]->() WHERE id(e) = $eid
                    SET e.t_invalid = $now
                $$, %s) AS (r agtype)""",
                (json.dumps({"eid": edge_id, "now": instant}),),
            )
            retired.append(str(edge_id))
    return retired


def merge(conn, group_id: str, session_id: str, keep_id: str, drop_id: str) -> dict:
    """Move everything from drop_id onto keep_id and delete drop_id."""
    if str(keep_id) == str(drop_id):
        raise MergeError("a node cannot be merged into itself")

    keep = _identity(conn, group_id, keep_id)
    drop = _identity(conn, group_id, drop_id)
    if keep is None:
        raise MergeError(f"node {keep_id} is not a node in this scope")
    if drop is None:
        raise MergeError(f"node {drop_id} is not a node in this scope")

    keep_name, keep_aliases = keep
    drop_name, drop_aliases = drop

    moved = 0
    touched_edges: list[str] = []
    for fact in _facts_touching(conn, drop_id):
        source = keep_id if fact["source"] == str(drop_id) else fact["source"]
        target = keep_id if fact["target"] == str(drop_id) else fact["target"]
        # A fact whose two endpoints were the two nodes being merged becomes a
        # self-edge on the survivor, which is the correct reading: it was always
        # a statement about one entity.
        # AGE has no `SET e = $map`, so the property map is spelled out from
        # whatever keys the original carried. Built from the keys rather than a
        # fixed list, so a property added later moves with the fact instead of
        # being quietly dropped by a repair tool nobody thought to update.
        keys = [k for k in fact["properties"] if _SAFE_KEY.fullmatch(k)]
        if len(keys) != len(fact["properties"]):
            raise MergeError(
                f"fact {fact['edge_id']} has a property name this cannot safely "
                f"rebuild: {sorted(set(fact['properties']) - set(keys))}"
            )
        prop_map = ", ".join(f"{k}: $props.{k}" for k in keys)
        row = conn.execute(
            f"""SELECT * FROM cypher('{GRAPH}', $$
                MATCH (a), (b)
                WHERE id(a) = $sid AND id(b) = $tid
                  AND a.group_id = $gid AND b.group_id = $gid
                CREATE (a)-[e:FACT {{{prop_map}}}]->(b)
                RETURN id(e)
            $$, %s) AS (eid agtype)""",
            (json.dumps({
                "sid": int(source), "tid": int(target),
                "gid": group_id, "props": fact["properties"],
            }),),
        ).fetchone()
        if row is None:
            raise MergeError(f"could not recreate fact {fact['edge_id']}")
        new_edge = str(row[0])
        touched_edges.extend((new_edge, str(fact["edge_id"])))

        # The vector moves with the fact. Without this the fact still exists in
        # the graph and silently stops being retrievable, which is the worst of
        # both outcomes.
        conn.execute(
            """UPDATE public.fact_embedding SET edge_id = %s::bigint
                WHERE edge_id::text = %s""",
            (new_edge, fact["edge_id"]),
        )
        conn.execute(
            f"""SELECT * FROM cypher('{GRAPH}', $$
                MATCH ()-[e:FACT]->() WHERE id(e) = $eid DELETE e RETURN 1
            $$, %s) AS (x agtype)""",
            (json.dumps({"eid": int(fact["edge_id"])}),),
        ).fetchall()
        moved += 1

    # Two live edges of the same kind between the same pair is legal in AGE
    # and forbidden by `graph_edge_active_uniq`, so it is resolved here,
    # before the mirror is asked to hold both.
    touched_edges.extend(_retire_collisions(conn, group_id, int(time.time())))

    # The dropped name becomes an alias, because a mention of it must resolve
    # to the survivor from now on - that is what makes this a merge rather than
    # a deletion with extra steps.
    aliases = list(dict.fromkeys([*keep_aliases, keep_name, drop_name, *drop_aliases]))
    conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH (n:Node) WHERE id(n) = $nid AND n.group_id = $gid
            SET n.aliases = $aliases RETURN id(n)
        $$, %s) AS (i agtype)""",
        (json.dumps({"nid": int(keep_id), "gid": group_id, "aliases": aliases}),),
    ).fetchall()

    conn.execute(
        "DELETE FROM public.node_embedding WHERE node_id::text = %s", (str(drop_id),)
    )
    conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH (n:Node) WHERE id(n) = $nid AND n.group_id = $gid
            DETACH DELETE n RETURN 1
        $$, %s) AS (x agtype)""",
        (json.dumps({"nid": int(drop_id), "gid": group_id}),),
    ).fetchall()

    # Both halves, once, after every change above. Edges first inside
    # `reconcile`, so a dropped node's rows cannot be removed while an edge
    # still references them - `graph_build` refuses to project a CSR over a
    # dangling endpoint rather than inventing a node.
    mirror.reconcile(
        conn,
        group_id,
        nodes=[str(keep_id), str(drop_id)],
        edges=touched_edges,
    )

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
