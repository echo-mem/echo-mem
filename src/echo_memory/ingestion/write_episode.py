"""write_episode: storage, resolution, and retrieval only, never inference
(see the design doc's MCP tool contract architecture pivot). Entities/facts
arrive already extracted by the calling agent."""

import time
import uuid

import psycopg

from echo_memory import attestation
from echo_memory.graph import cardinality, relation_alias
from echo_memory.graph import epoch as graph_epoch
from echo_memory.index import maintain as index_maintain
from echo_memory.infra.logging import get_logger, log_write_episode
from echo_memory.infra.project import UNKNOWN as PROJECT_UNKNOWN
from echo_memory.ingestion import relation_hint
from echo_memory.ingestion.embeddings import Prefetched
from echo_memory.ingestion.neighbourhood import MAX_FACTS_CONSULTED, related_entities
from echo_memory.ingestion.resolution import (
    ResolutionError,
    _exact_match,
    resolve_entities,
)
from echo_memory.retrieval import bm25
from echo_memory.retrieval.query_memory import query_memory

MAX_ENTITIES = 200
MAX_FACTS = 200
MAX_STRING_LEN = 4000
VALID_CONFIDENCE = {"extracted", "inferred", "ambiguous"}

# How one fact bears on another, when the session said so. This is the field
# that makes a graph answer "why" rather than "what looks similar", and it is
# deliberately a small closed set rather than free text: a traversal has to
# know which end of an edge is the cause, and it cannot learn that from a
# string it has never seen.
#
# Never inferred here. The server does not call an LLM, and statistical causal
# discovery over agent memory is unsolved - the design doc says never attempt
# it, and this is where that decision is enforced. A hint is present only
# because a caller read it in what the session actually stated.
#
# Absent is a valid answer and the common one. Most facts relate
# associatively, and claiming otherwise would fill the graph with causality
# that nobody asserted.
VALID_CAUSAL_HINTS = {"caused_by", "led_to", "enabled_by", "blocked_by", "contradicts"}

# Which end of an edge is the cause, per hint, written source-first. AGE stores
# the edge as (source)-[e]->(target), so a traversal needs this to walk in the
# direction causality actually runs rather than the direction the sentence
# happened to be phrased in.
#
# "A led_to B" and "B caused_by A" are the same claim written from opposite
# ends, and a caller will use whichever fits the sentence it just read.
# Collapsing them here means a chain is assembled correctly either way.
#
# contradicts is absent on purpose: it is symmetric and carries no direction,
# so it is reported alongside a chain rather than walked as part of one.
CAUSE_IS_SOURCE = {"led_to"}
CAUSE_IS_TARGET = {"caused_by", "enabled_by", "blocked_by"}

# First-use onboarding nudge (CEO plan scope decision #6): after exactly
# this many write_episode calls for a group_id, attach a live digest sample
# to the response so a single-user v1a audience notices the digest feature
# exists. Not "adoption risk mitigation" at this scale, just a nudge.
ONBOARDING_NUDGE_AT_COUNT = 3

_logger = get_logger("write_episode")


def embedding_text(source: str, target: str, fact: str) -> str:
    """What actually gets embedded for a fact: its two entity names, then the
    fact.

    The entity names are structure the store already has and never put into the
    vector, while the question an agent asks is entity-shaped - "what do I know
    about updateSquad". Measured over 219 cases, by query shape:

        query names both entities   MRR 0.604 -> 0.776
        query names one entity      MRR 0.579 -> 0.659
        query names neither         MRR 0.976 -> 0.959

    The first row is the eval's own query shape and therefore its most
    flattering: the query is literally a substring of the embedded text, which
    is how one games a benchmark. The second is the honest number - a real
    question usually names one of the things it is about - and the third is the
    cost, a small dilution when the query names nothing.

    Also measured and rejected: embedding only the fact's first sentence, the
    "claim" half of a claim/detail split. That scored WORSE than the full text
    (MRR 0.604 -> 0.582), because the entity names a query matches on often sit
    in the evidence half, and truncating discards them. Prepending the names
    and then shortening does beat prepending alone (0.776 vs 0.751), so the
    split may be worth revisiting - but the names are doing the work, not the
    brevity.
    """
    return f"{source} {target}. {fact}" if source and target else fact


def _not_stored(result: dict) -> dict:
    """Say plainly, in the response, when an episode changed nothing.

    Three different paths end with an empty `edges_created`, and from a
    caller's side they are indistinguishable without inspecting which other
    key happens to be populated:

      refused   validation rejected it - too long, or a source naming an
                entity the episode did not declare
      deferred  an entity mention was similar enough to an existing node to
                be worth asking about and not similar enough to merge, so the
                episode was held rather than attached to a guess
      unchanged every fact in it already exists, unaltered

    The deferred case is the one that hurts at scale and the one that looks
    most like success: it returns a well formed response, no error anywhere,
    `isError` false, and nothing stored. A customer loading 26,633 facts read
    that as 26,633 successes and stored 1,650.

    So the response now states it. A caller that checks nothing else still
    sees `stored: false` and a `not_stored` reason naming which of the three
    happened, instead of having to know that an empty list in one key and a
    populated list in another together mean "we did not write your data".
    """
    created = result.get("edges_created") or []
    superseded = result.get("superseded") or []
    restated = result.get("restated") or []
    deferred = result.get("ambiguous_entities") or []

    if created or superseded:
        result["stored"] = True
        # A partially deferred episode used to report success and nothing
        # else. Nine of ten facts dropped looked exactly like ten of ten
        # written, which is how 680 LoCoMo turns became 336 facts with the
        # ingest reporting success throughout. If anything was held back, say
        # so on the success path too.
        if deferred:
            result["partial"] = True
            result["partial_detail"] = (
                f"{len(created) + len(superseded)} fact(s) stored; the rest were "
                f"held on ambiguous entities. Pass entity_resolutions and "
                f"re-send to store them."
            )
        return result

    result["stored"] = False
    if result.get("error"):
        kind = result.pop("_kind", "refused")
        result["not_stored"] = kind
        # Stated rather than left to be inferred from the message. A write
        # path with no retry guidance makes every caller guess, and the two
        # wrong guesses are opposite: hammering a validation error forever, or
        # dropping data on a database blip.
        result["retryable"] = kind == "unavailable"
        if kind == "unavailable":
            result["not_stored_detail"] = (
                "the store could not be reached, so nothing was written. "
                "This one is worth retrying: the episode is unchanged and "
                "re-sending it is safe."
            )
    elif result.get("ambiguous_entities"):
        mentions = ", ".join(
            str(a.get("mention")) for a in result["ambiguous_entities"][:3]
        )
        result["not_stored"] = "deferred"
        result["not_stored_detail"] = (
            f"held on ambiguous entities ({mentions}). Nothing was written. "
            "Pass entity_resolutions to say which existing node each mention "
            "is, or {\"resolved_to\": \"new\"} if it is a new one."
        )
    elif restated:
        result["not_stored"] = "unchanged"
        result["not_stored_detail"] = (
            f"{len(restated)} fact(s) already exist word for word, so nothing "
            f"changed. This is a success, not a failure: re-sending will not "
            f"store them either."
        )
    else:
        # Reached by an episode that declared entities and asserted no facts.
        # It is not "unchanged" - nodes may well have been created - and
        # saying so was wrong in the one case it could fire.
        result["not_stored"] = "no_facts"
        result["not_stored_detail"] = (
            "this episode asserted no facts. Any new entities in it were "
            "registered, and a fact naming them will attach to those nodes."
        )
    return result


def _refused(reason: str, kind: str = "refused") -> dict:
    """A refusal, shaped like every other answer this function gives.

    `kind` separates a request that will never work from one that might. A
    caller is entitled to know whether retrying is pointless or correct, and
    before this everything that went wrong came back saying "refused", which
    tells a retry loop to give up on an outage it should wait out.

    It used to be `{"error": ...}` and nothing else, which quietly made the
    only reliable success check impossible. A caller cannot ask
    `len(result["edges_created"])` on a response that has no such key, so the
    checks people actually write are "did it return" or "did it throw" - and
    a refusal does neither. It returns, without raising, having stored
    nothing.

    That is not hypothetical. A customer bulk loading 26,633 facts counted
    every non-null response as a success and stored 1,650, because roughly
    nineteen thousand episodes were refused by validation and every refusal
    looked exactly like a write that had worked. Validation also happens
    before anything touches the graph, so those refusals left no audit entry
    either: from the outside the writes simply evaporated.

    Carrying the empty lists costs nothing and makes one check correct
    everywhere: `edges_created` is empty on every path that stored nothing,
    whether it was refused, deferred for ambiguity, or accepted and found to
    change nothing.
    """
    return _not_stored({"error": reason, "edges_created": [], "superseded": [],
                        "ambiguous_entities": [], "_kind": kind})


class ValidationError(Exception):
    pass


class InCallCollision(ValidationError):
    """Two facts in one call share an identity and say different things.

    Raised inside the transaction when the collision only appears after
    resolution, so the episode rolls back whole. See `_collision_message`."""


def _identity(fact: dict) -> tuple[str, str, str]:
    return (fact.get("source"), fact.get("target"), fact.get("relation_type"))


def _content(fact: dict) -> tuple:
    """What `_restates` compares. Two facts equal on this and on identity
    are one fact said twice, and the second is a restatement."""
    return (fact.get("fact"), fact.get("confidence"), fact.get("causal_hint"))


def _collision_message(first: int, second: int, fact: dict, resolved: bool = False) -> str:
    """Why a call holding two facts with one identity is refused (#311).

    A fact's identity is (source, target, relation_type). Across calls a
    second fact with an existing identity is a correction and supersedes the
    first. Inside one call there is no "later": a loader sending two passages
    that both `describes` one page meant both, and collapsing them retired a
    fact the caller never saw stored while the call reported `stored: true`.
    `graph_edge_active_uniq` allows one live edge per identity, so keeping
    both is not possible either. Refusing before anything is written is the
    only answer that loses nothing silently.
    """
    how = (
        "their names resolve to the same entities, so they"
        if resolved else "they"
    )
    return (
        f"facts[{first}] and facts[{second}] share source "
        f"{fact.get('source')!r}, target {fact.get('target')!r} and "
        f"relation_type {fact.get('relation_type')!r} but say different things; "
        f"{how} would be one fact, and the second would replace the first. "
        "Nothing was written. To keep both, give each its own target entity, "
        "use a different relation_type, or join the two texts into one fact. "
        "To replace an earlier fact, send the new one in a later call."
    )


#: Seconds of clock disagreement tolerated on `valid_from` before it counts as
#: the future. A caller stamping "now" from its own clock is the common case,
#: and 24ms of Colima skew has already turned a 3-day window into 4 elsewhere
#: in this project. A minute is generous and still refuses a real future date.
_CLOCK_SLACK = 60


def _validate_valid_from(fact: dict) -> None:
    """`valid_from`: when the world started matching this fact.

    Optional, and absent means "now", which is what every fact written before
    this existed means too. Present, it is unix seconds and it is the only
    way to say that something became true before you were told about it - the
    distinction between valid time and transaction time that the store now
    keeps.

    A future value is refused. A fact that will become true is a different
    feature (nothing invalidates it when the moment arrives, and every as-of
    read before then would have to know to exclude it), and accepting the
    value while not implementing the behaviour is how a setting ends up
    meaning nothing.
    """
    raw = fact.get("valid_from")
    if raw is None:
        return
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValidationError(
            f"valid_from must be unix seconds as an integer, got {raw!r}"
        )
    if raw <= 0:
        raise ValidationError(f"valid_from must be a positive instant, got {raw!r}")
    if raw > int(time.time()) + _CLOCK_SLACK:
        raise ValidationError(
            "valid_from is in the future. A fact that becomes true later is "
            "not supported: nothing would invalidate it when the moment "
            "arrives."
        )


def _validate(entities: list[dict], facts: list[dict]) -> None:
    if len(entities) > MAX_ENTITIES:
        raise ValidationError(f"too many entities: {len(entities)} > {MAX_ENTITIES}")
    if len(facts) > MAX_FACTS:
        raise ValidationError(f"too many facts: {len(facts)} > {MAX_FACTS}")

    entity_names = set()
    for entity in entities:
        name = entity.get("name", "")
        if not name or len(name) > MAX_STRING_LEN:
            raise ValidationError(f"invalid entity name: {name[:80]!r}")
        entity_names.add(name)

    for fact in facts:
        if len(fact.get("fact", "")) > MAX_STRING_LEN:
            raise ValidationError("fact text too long")
        if fact.get("confidence") not in VALID_CONFIDENCE:
            raise ValidationError(f"invalid confidence: {fact.get('confidence')!r}")
        # Absent and null both mean "associative", which is the common case and
        # is not an error. A value that is neither absent nor one of the five
        # is, and it is refused rather than dropped: a hint nobody can traverse
        # is worse than no hint, because the fact reads as causally typed and
        # answers nothing.
        hint = fact.get("causal_hint")
        if hint is not None and hint not in VALID_CAUSAL_HINTS:
            raise ValidationError(
                f"invalid causal_hint: {hint!r}, expected one of "
                f"{sorted(VALID_CAUSAL_HINTS)} or omit it"
            )
        if fact.get("source") not in entity_names:
            raise ValidationError(f"fact source {fact.get('source')!r} not in entities")
        if fact.get("target") not in entity_names:
            raise ValidationError(f"fact target {fact.get('target')!r} not in entities")
        _validate_valid_from(fact)

    # Two facts with one identity in one call (#311). Identical content is a
    # restatement and stays allowed; the loop records it as `restated`.
    seen: dict[tuple, int] = {}
    for index, fact in enumerate(facts):
        key = _identity(fact)
        if key in seen:
            if _content(facts[seen[key]]) != _content(fact):
                raise InCallCollision(_collision_message(seen[key], index, fact))
        else:
            seen[key] = index


def _create_node(conn, group_id: str, name: str, type_: str, embedder) -> str:
    # The id comes from `public.graph_node_id_seq`, seeded by migration 0045
    # to continue AGE's numbering exactly. `graph_node_name_uniq` is the
    # relational counterpart of migration 0016's index, so the race
    # `_create_or_find_node` catches still raises here.
    row = conn.execute(
        """INSERT INTO public.graph_node (node_id, group_id, name, type)
           VALUES (nextval('public.graph_node_id_seq'), %s, %s, %s)
           RETURNING node_id::text""",
        (group_id, name, type_),
    ).fetchone()
    node_id = row[0]
    embedding = embedder.embed(name)
    conn.execute(
        "INSERT INTO public.node_embedding (node_id, group_id, embedding) VALUES (%s::bigint, %s, %s)",
        (node_id, group_id, embedding),
    )
    return node_id


def _append_alias(conn, node_id: str, alias: str) -> None:
    # `NOT (%s = ANY(aliases))` is Cypher's `NOT $alias IN n.aliases`: an
    # exact, case-sensitive membership test. Entity resolution matches
    # aliases case-insensitively; this one does not, and must not, because
    # two spellings of a name are both worth recording.
    conn.execute(
        """UPDATE public.graph_node
              SET aliases = aliases || %s::text[]
            WHERE node_id = %s::bigint
              AND NOT (%s = ANY(aliases))""",
        ([alias], node_id, alias),
    )


def _find_active_edge(
    conn, group_id: str, source_id: str, target_id: str, relation_type: str
) -> tuple[str, str, str, str | None, int] | None:
    """Returns (edge_id, fact_text, confidence, causal_hint, t_valid).

    fact_text so a supersession's audit entry can record before_fact rather
    than only an id; the other two so `_restates` can tell a genuine rewrite
    from an identical one. Those three are the whole content of an edge: the
    identity key is (group_id, source, target, relation_type) and everything
    else about a fact lives in these.

    Read off the edge table rather than through Cypher, for the same reason
    _adjacent is. `MATCH (a)-[e:FACT]->(b) WHERE id(a) = $sid AND id(b) = $tid`
    cannot use an index: AGE expands the match and filters afterwards, so every
    call walked every FACT edge in the scope. At 776 facts that was 651 ms per
    call and 93% of a six-fact write.

    start_id and end_id are indexed alongside group_id by migration 0013, which
    is the index this query wanted all along.
    """
    row = conn.execute(
        """SELECT edge_id::text, fact, confidence, causal_hint, t_valid
             FROM public.graph_edge
            WHERE group_id = %s
              AND start_id = %s::bigint
              AND end_id = %s::bigint
              AND relation_type = %s
              AND t_invalid IS NULL
            LIMIT 1""",
        (group_id, str(source_id), str(target_id), relation_type),
    ).fetchone()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3], int(row[4])


def _find_live_values(
    conn, group_id: str, source_id: str, names: list[str]
) -> list[tuple[str, str, tuple[str, str, str, str | None, int]]]:
    """Every live value a subject holds for one slot, oldest first.

    `names` is every relation name in the slot (`relation_alias.slot_names`):
    the canonical name and any declared aliases of it. Each value is
    `(target_id, relation_type, edge)` where `edge` has the shape
    `_find_active_edge` returns, so `_restates` and the supersession path
    read both the same way.

    For a relation declared single-valued (`graph/cardinality.py`). There the
    key that matters is (group_id, source, relation_type) WITHOUT the target:
    a new employer is a new target, and `_find_active_edge` matches on the
    target, so it finds nothing and the old employer stays live.

    ALL of them, in a stated order. `_find_active_edge` is `LIMIT 1` with no
    `ORDER BY`, which is sound only because `graph_edge_active_uniq` allows
    one live row for its key. No index bounds this key - the unique index
    includes `end_id`, so it cannot - which means more than one live row is
    possible here, and retiring whichever one a scan returned first would
    leave the rest live with nothing reporting it. A declaration is refused
    over data that already holds two, and every write below leaves at most
    one, so in a store this code has always written the list has zero or one
    entries. It is written for the store that got there some other way.

    Ordered by `t_valid` and then by edge id, so the audit rows of a
    multiple retirement come out in the order the facts became true, and the
    same on every run.

    `graph_edge_start_idx (group_id, start_id)` is the index available to
    it: the one `_find_active_edge` is served by, with one column fewer in
    the filter.
    """
    rows = conn.execute(
        """SELECT end_id::text, relation_type, edge_id::text, fact, confidence,
                  causal_hint, t_valid
             FROM public.graph_edge
            WHERE group_id = %s
              AND start_id = %s::bigint
              AND relation_type = ANY(%s::text[])
              AND t_invalid IS NULL
            ORDER BY t_valid, edge_id""",
        (group_id, str(source_id), names),
    ).fetchall()
    return [(r[0], r[1], (r[2], r[3], r[4], r[5], int(r[6]))) for r in rows]


def _next_value_after(
    conn, group_id: str, source_id: str, target_id: str, names: list[str],
    instant: int,
) -> int | None:
    """When the subject's next OTHER value began, after `instant`.

    Live or retired. A fact arriving older than the current value is stored
    closed, and "closed where the current value took over" is only right
    when nothing else sits in between. Told Globex from day 3, then Initech
    from day 2, then Acme from day 1: Acme was the value until Initech on day
    2, not until Globex on day 3, and closing it at the live value's
    `t_valid` would have Acme and Initech both true through day 2.

    A fact whose window is empty was never true at any instant and bounds
    nothing, so it is skipped.
    """
    row = conn.execute(
        """SELECT t_valid
             FROM public.graph_edge
            WHERE group_id = %s
              AND start_id = %s::bigint
              AND relation_type = ANY(%s::text[])
              AND end_id <> %s::bigint
              AND t_valid > %s
              AND (t_invalid IS NULL OR t_invalid > t_valid)
            ORDER BY t_valid, edge_id
            LIMIT 1""",
        (group_id, str(source_id), names, str(target_id), instant),
    ).fetchone()
    return None if row is None else int(row[0])


def _close_overlapped(
    conn, group_id: str, source_id: str, target_id: str, names: list[str],
    instant: int,
) -> list[tuple[str, str]]:
    """End, at `instant`, any RETIRED value whose window runs across it.

    The other half of `_next_value_after`. Told Globex from day 3, then Acme
    from day 1 (stored closed, day 1 to day 3), then Initech from day 2:
    Initech is closed at day 3 correctly, and Acme's window still says it was
    the value until day 3. An `as_of` read on day 2 returns both. The fact
    that arrived in the middle ends its predecessor, exactly as a live write
    ends a live predecessor; the predecessor just happens to be closed
    already.

    Only `t_invalid` moves. `t_expired` is when this store stopped asserting
    the fact as current, and that did not happen now - for a fact stored
    closed it never happened at all - so moving it would put the fact into
    `known_at` reads it was never part of.

    Live values are not touched here; `write_episode` retires those and
    reports them. Returns `(edge_id, fact)` for each window shortened.
    """
    rows = conn.execute(
        """UPDATE public.graph_edge
              SET t_invalid = %s
            WHERE group_id = %s
              AND start_id = %s::bigint
              AND relation_type = ANY(%s::text[])
              AND end_id <> %s::bigint
              AND t_invalid IS NOT NULL
              AND t_valid < %s
              AND t_invalid > %s
        RETURNING edge_id::text, fact""",
        (
            instant, group_id, str(source_id), names, str(target_id),
            instant, instant,
        ),
    ).fetchall()
    return sorted(((r[0], r[1]) for r in rows), key=lambda r: int(r[0]))


def _find_closed_restatement(
    conn, group_id: str, source_id: str, target_id: str, fact: dict,
    t_valid: int, t_invalid: int,
) -> str | None:
    """The id of a fact already stored closed over exactly this window, saying
    exactly this.

    A fact that arrives older than the current value of a single-valued
    relation is stored already closed (see `write_episode`). It is therefore
    never live, so `_find_active_edge` cannot see it, and without this a
    re-sent episode would store the same closed sentence again on every
    retry - the accumulation `_restates` exists to stop, reached by the one
    path that check does not cover.

    The window is part of the match. The same sentence with a different
    `valid_from` is a different claim about when it was true, and is stored.
    """
    row = conn.execute(
        """SELECT edge_id::text
             FROM public.graph_edge
            WHERE group_id = %s
              AND start_id = %s::bigint
              AND end_id = %s::bigint
              AND relation_type = %s
              AND t_valid = %s
              AND t_invalid = %s
              AND fact = %s
              AND confidence = %s
              AND causal_hint IS NOT DISTINCT FROM %s
            ORDER BY edge_id
            LIMIT 1""",
        (
            group_id, str(source_id), str(target_id), fact["relation_type"],
            t_valid, t_invalid, fact["fact"], fact["confidence"],
            fact.get("causal_hint"),
        ),
    ).fetchone()
    return None if row is None else row[0]


def _restates(existing: tuple[str, str, str, str | None, int], fact: dict) -> bool:
    """Whether this fact says exactly what the active edge already says.

    Edge identity is (source, target, relation_type) and never the text, and
    _create_edge used to run unconditionally, so writing the same episode
    twice created a second edge, ended the first, and emitted a supersession
    whose before_fact equalled its after_fact. Every call reported stored.

    That is not a theoretical tidiness problem. It is the mechanism behind a
    customer edge carrying 47 versions of one sentence, and behind 543 writes
    producing 112 facts while they were billed per write for restating what
    the store already held. Reproduced 2026-10-21: three identical writes gave
    three versions, one distinct text, and before == after on both audit rows.

    It also made `not_stored: "unchanged"` unreachable for any episode holding
    a ready fact, so the branch whose message says everything already exists
    could only fire where that message was false.

    All three content fields are compared, not just the text. The identity key
    fixes the first three properties of an edge; `fact`, `confidence` and
    `causal_hint` are the rest of it, so a fact retyped from inferred to
    extracted, or given a causal hint it lacked, is a real change and must
    supersede. Only an exact restatement is a no-op.
    """
    _, old_fact, old_confidence, old_hint, _t_valid = existing
    return (
        old_fact == fact["fact"]
        and old_confidence == fact["confidence"]
        and old_hint == fact.get("causal_hint")
    )


def _invalidate_edge(
    conn, edge_id: str, t_invalid: int, t_expired: int | None = None
) -> None:
    """Retire a fact, in both of the two times it has.

    `t_invalid` is when the world stopped matching it. `t_expired` is when
    this store stopped asserting it. They are the same instant for a plain
    supersession and are NOT the same instant for a correction: a fact that
    was wrong from the day it was written stops being valid at its own
    t_valid and stops being asserted now.

    `t_expired` defaults to `t_invalid` so that every existing caller keeps
    the behaviour it had.
    """
    conn.execute(
        """UPDATE public.graph_edge
              SET t_invalid = %s, t_expired = %s
            WHERE edge_id = %s::bigint""",
        (t_invalid, t_invalid if t_expired is None else t_expired, edge_id),
    )


def _create_or_find_node(conn, group_id: str, name: str, type_: str, embedder) -> str:
    """Create the node, unless another writer created it first.

    Resolution decided this name was new by reading before writing, and nothing
    makes that atomic. One writer and the read is a good enough proxy for the
    truth; two - Claude Code and Cursor in the same second, or any two agents on
    one hosted account - and both can see "no such node" before either commits.

    Migration 0016's unique index makes the second write fail instead of
    succeeding into a split entity. Catching it here turns the loser of the
    race into a normal resolution: the row the winner committed is exactly what
    _exact_match would have returned had the read happened a moment later.

    The savepoint is what makes that possible. A unique violation aborts the
    enclosing transaction in Postgres, so without one the whole episode is lost
    to a race that has already resolved itself correctly.
    """
    try:
        with conn.transaction():
            return _create_node(conn, group_id, name, type_, embedder)
    except psycopg.errors.UniqueViolation:
        existing = _exact_match(conn, group_id, name)
        if existing is None:
            # The index fired and yet nothing matches: not a race, and not
            # something to paper over.
            raise
        _logger.info(
            "node_created_concurrently", extra={"group_id": group_id, "entity": name}
        )
        return existing[0]


def _create_edge(
    conn,
    group_id: str,
    source_id: str,
    target_id: str,
    fact: dict,
    session_id: str,
    episode_id: str,
    t_valid: int,
    t_created: int,
    embedder,
    project: str,
    agent_id: str,
) -> str:
    # Apache AGE drops a property whose value is null at CREATE time, so a None
    # here does not store `agent_id: null` - it stores no agent_id key at all,
    # silently. That is how 30 facts in the author's own store ended up
    # unattributable: a long-lived MCP server process that had imported this
    # module before agent_id existed kept writing through it for 16 days. The
    # data looks fine until something asks who wrote a fact, and by then the
    # session that could have answered is gone.
    #
    # Raising is the point. A fact whose author is unknown cannot evidence a
    # cross-tool recall save, which is the one measurement this project exists
    # to make, so losing the write is strictly better than keeping a fact that
    # quietly cannot be counted.
    if not agent_id:
        raise ValidationError(
            f"refusing to write a fact with no agent_id (got {agent_id!r}). "
            "Every fact records who wrote it; see server.py's _author_of."
        )
    # Same null-drop, one property over, and it went unnoticed because the
    # consequence is quieter than a missing author. Seven facts in this store
    # carry no project key at all - six of them written the day this was found.
    # A fact with no project gives its nodes no project, and duplicate_candidates
    # drops any pair with no project in common, so the entity becomes invisible
    # to the review queue built to catch exactly this kind of thing.
    #
    # Coerced rather than refused: 'unknown' is what migration 0003 backfilled
    # and what the project filter already understands, so the honest
    # representation of "nobody said" exists. Absent is not that value - it is
    # the absence of any value, which nothing downstream can filter on.
    project = project or PROJECT_UNKNOWN
    # Both endpoints must belong to this group. resolution.py already refuses a
    # resolved_to from another scope, so reaching here with a foreign node means
    # some other path produced the id - which is exactly when a second check
    # earns its place. Matching on id alone let one account attach an edge to
    # another account's entity, demonstrated against a real database before
    # this landed.
    # INSERT ... SELECT rather than VALUES, because the endpoint check above
    # is the join: no row comes back unless both nodes exist AND both are in
    # this group. Cypher expressed the same thing as a MATCH that simply
    # matched nothing.
    #
    # `causal_hint` is written as a real NULL. AGE dropped a null-valued
    # property at CREATE, so an untyped fact carried no key at all; that was
    # the intended representation of "associative" and every v1a-era fact
    # looks like it. A nullable column says the same thing with one shape
    # instead of two, and every reader already treats them alike.
    row = conn.execute(
        """INSERT INTO public.graph_edge (
               edge_id, group_id, start_id, end_id, relation_type, fact,
               confidence, causal_hint, t_valid, t_invalid, t_created,
               t_expired, project, agent_id, provenance)
           SELECT nextval('public.graph_edge_id_seq'), %(gid)s::text,
                  a.node_id, b.node_id, %(rel)s::text, %(fact)s::text,
                  %(confidence)s::text, %(causal_hint)s::text,
                  %(t_valid)s::bigint, NULL, %(t_created)s::bigint, NULL,
                  %(project)s::text, %(agent_id)s::text,
                  jsonb_build_object('session_id', %(session_id)s::text,
                                     'source_episode_id', %(episode_id)s::text)
             FROM public.graph_node a, public.graph_node b
            WHERE a.node_id = %(sid)s::bigint
              AND b.node_id = %(tid)s::bigint
              AND a.group_id = %(gid)s
              AND b.group_id = %(gid)s
        RETURNING edge_id::text""",
        {
            "sid": str(source_id),
            "tid": str(target_id),
            "rel": fact["relation_type"],
            "fact": fact["fact"],
            "confidence": fact["confidence"],
            "causal_hint": fact.get("causal_hint"),
            "t_valid": t_valid,
            # When this store began asserting the fact, which is only the
            # same instant as t_valid when the caller did not backdate.
            "t_created": t_created,
            "gid": group_id,
            "session_id": session_id,
            "episode_id": episode_id,
            "project": project,
            "agent_id": agent_id,
        },
    ).fetchone()
    if row is None:
        # Through Cypher this was a MATCH that found nothing, and the next
        # line raised TypeError on a None row - a crash that named neither
        # the scope nor the ids. Both endpoints are checked here for the
        # reason the comment above gives, so say which check failed.
        raise ValidationError(
            f"cannot attach a fact to nodes {source_id} and {target_id}: "
            f"one of them does not exist or does not belong to {group_id}"
        )
    edge_id = row[0]
    embedding = embedder.embed(
        embedding_text(fact.get("source", ""), fact.get("target", ""), fact["fact"])
    )
    conn.execute(
        "INSERT INTO public.fact_embedding (edge_id, group_id, embedding) VALUES (%s::bigint, %s, %s)",
        (edge_id, group_id, embedding),
    )
    # Not attested here. `attestation.claims_of` reads the fact back out of
    # `public.graph_edge` and `public.graph_node`, and those rows do not exist
    # until the mirror is reconciled at the end of the transaction. Attesting
    # per fact would mean reconciling per fact, and a per-fact reconcile
    # cannot be correct: a supersession is by definition a second edge with
    # the same (start, end, relation) tuple as the one it replaces -
    # `_find_active_edge` looks the original up by exactly that tuple - and
    # the replacement is created BEFORE the original is retired. Landing the
    # replacement alone hits `graph_edge_active_uniq`, measured:
    #
    #     UniqueViolation: duplicate key value violates unique constraint
    #     "graph_edge_active_uniq"
    #
    # AGE carries no such index, so that failure does not exist on that side.
    # `write_episode` attests the whole episode after the batch reconcile, in
    # creation order, which is the same chain order attesting inline produced.
    return edge_id


def _increment_write_episode_count(conn, group_id: str) -> int:
    (count,) = conn.execute(
        """
        INSERT INTO public.group_state (group_id, write_episode_count)
        VALUES (%s, 1)
        ON CONFLICT (group_id) DO UPDATE
            SET write_episode_count = group_state.write_episode_count + 1
        RETURNING write_episode_count
        """,
        (group_id,),
    ).fetchone()
    return count


def _write_audit_entry(conn, group_id: str, session_id: str, **fields) -> None:
    # Stamped by the process doing the writing, which is the only place that
    # knows. An MCP stdio server holds the code it imported at spawn, so the
    # version on disk says nothing about what is actually running - and that
    # gap has already cost this store 30 facts with no author and 7 with no
    # project. `health` compares this against its own version and says
    # "restart your client" instead of leaving it to be found in the data.
    from echo_memory import __writer_version__

    columns = ["group_id", "session_id", "writer_version"] + list(fields.keys())
    values = [group_id, session_id, __writer_version__] + list(fields.values())
    placeholders = ", ".join(["%s"] * len(values))
    conn.execute(
        f"INSERT INTO public.audit_entry ({', '.join(columns)}) VALUES ({placeholders})",
        values,
    )


def _prefetch_names(embedder, entities: list[dict]):
    """Embed the entity names in one pass, before resolution needs them.

    A transformer pays fixed per-call overhead that one text bears alone and
    many share: the texts a six-fact episode embeds cost 90.5 ms one call each
    and 7.9 ms batched, a quarter of a 330 ms write.

    Names only, here. Which facts get written is not known until resolution has
    said which mentions are ambiguous, and a fact touching an ambiguous mention
    is deferred and never embedded - so predicting them all up front does work
    the write then discards. The fact texts join the same batch cache later,
    once the answer exists.
    """
    return Prefetched(embedder, [e.get("name", "") for e in entities])


def write_episode(
    conn,
    group_id: str,
    session_id: str,
    entities: list[dict],
    facts: list[dict],
    resolutions: dict[str, dict] | None,
    embedder,
    project: str = PROJECT_UNKNOWN,
    agent_id: str = PROJECT_UNKNOWN,
    assume_new: bool = False,
) -> dict:
    # Every mention in this episode is a new entity, said once instead of
    # named one at a time.
    #
    # The deferral exists because two names that look alike might be one
    # thing, and guessing is worse than asking. But a caller recording "here
    # is a function I just found" already knows the answer, and making it
    # discover the question first costs a round trip per write. A store of
    # mostly-distinct names - source symbols, bug titles, player names -
    # spends that round trip on nearly every call and answers "new" every
    # time.
    #
    # This is exactly equivalent to passing resolved_to "new" for each
    # entity, which is what callers were doing reactively. Explicit
    # resolutions still win: a caller that names one entity and assumes the
    # rest is saying something more specific, and specificity should not be
    # overridden by a default.
    resolutions = dict(resolutions or {})
    if assume_new:
        for entity in entities:
            name = (entity or {}).get("name")
            if name and name not in resolutions:
                resolutions[name] = {"resolved_to": "new"}
    start = time.perf_counter()

    try:
        # Checked here, before any row is written, so a caller with a broken
        # config gets one clean error instead of a half-written episode. The
        # same condition is re-checked in _create_edge, which is the only place
        # that can actually lose the value; see the note there.
        if not agent_id:
            raise ValidationError(
                f"refusing to write a fact with no agent_id (got {agent_id!r}). "
                "Set ECHO_MEMORY_AGENT_ID, or pass agent_id explicitly."
            )
        _validate(entities, facts)
    except ValidationError as e:
        log_write_episode(
            _logger, group_id, session_id, len(entities), len(facts), 0, 0,
            (time.perf_counter() - start) * 1000, error=str(e),
            stored=False, not_stored="refused",
        )
        return _refused(str(e))

    # After validation, never before. Prefetching reads every entity name, so
    # on a malformed episode it embedded the bad input and failed there -
    # turning clean ValidationErrors into whatever the embedder happened to
    # raise. A speed-up must not change what a caller is told went wrong.
    embedder = _prefetch_names(embedder, entities)

    episode_id = str(uuid.uuid4())
    now = int(time.time())
    edges_created: list[str] = []
    # (edge_id, source node, source name, relation) per created fact, for
    # `relation_hint` after the commit.
    created_on: list[tuple[str, str, str, str]] = []
    # Supersession is the commonest contradiction and it already happens here:
    # a fact with the same (source, relation_type, target) invalidates its
    # predecessor and writes an audit entry. The response never said so, so the
    # agent that just overwrote something it wrote last week had no way to know.
    # Reporting it costs nothing and is higher-frequency than anything a
    # dedicated contradiction detector would find.
    superseded: list[dict] = []
    # Facts that already existed word for word. Counted rather than silently
    # skipped: "I stored nothing because you already told me" and "I stored
    # nothing and will not say why" are different answers, and only one of
    # them lets a caller stop retrying.
    restated: list[str] = []
    # Facts stored already closed, because they are older than the current
    # value of a single-valued relation. Reported for the same reason
    # `superseded` is: the caller asked to record something and what happened
    # is not what a bare `edges_created` suggests. The fact IS stored and is
    # what an `as_of` read inside its window returns; it is not current, and
    # a caller that believes it is will be surprised by the next read.
    backdated: list[dict] = []
    # Whether this episode shortened the window of a fact that was already
    # retired. See the note where the index is maintained, below.
    history_rewritten = False
    onboarding_sample: dict | None = None

    try:
        with conn.transaction():
            # One writer per group, stated rather than inherited.
            #
            # Everything below is an unlocked read-modify-write: _find_active_edge
            # then _create_edge then _invalidate_edge, and resolve_entities has the
            # same shape around exact-match-or-create. Two agents writing one triple
            # concurrently would both see no existing edge and leave two active
            # ones - or two nodes for one entity, which IS criterion 6's duplicate
            # bar, inflated by the very command meant to make that gate measurable.
            #
            # That race does not currently happen, and the reason is an accident:
            # _increment_write_episode_count below is an upsert on group_state keyed
            # by group_id, and being the transaction's first statement it takes a
            # row lock held to commit. A review flagged the missing lock; a test
            # written to prove the race passed without one, which is how the
            # accident surfaced.
            #
            # It is made explicit here because nothing records that the counter is
            # load-bearing. Move it, make it conditional, or drop the counter, and
            # the serialisation disappears silently at exactly the moment six
            # clients start writing. Transaction-scoped, so it releases on commit or
            # rollback with no unlock path to forget, and free at one writer.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{group_id}",)
            )
            # No graph-wide gate beside it any more. That existed for the one
            # case a per-scope lock could not cover - AGE's label catalogue
            # was per GRAPH, so two writers in two scopes took different keys
            # here and still met inside AGE. The graph is two ordinary tables
            # now and they meet at row level, so the per-scope lock is the
            # whole of what is needed. See infra/graphlock.py.
            call_count = _increment_write_episode_count(conn, group_id)
            # Corpus statistics for the lexical ranker, rebuilt every few
            # hundred writes rather than per write or never. Inside this
            # transaction because it is already holding the scope's lock, so
            # two writers cannot rebuild at once. See bm25.refresh_if_due for
            # the cost, which is why this is amortised rather than skipped.
            bm25.refresh_if_due(conn, group_id, call_count)

            outcome = resolve_entities(conn, group_id, entities, resolutions, embedder)

            entities_by_name = {e["name"]: e for e in entities}
            name_to_node_id = dict(outcome.resolved)

            # Which facts can be written now: a fact touching an ambiguous mention
            # waits for the caller to say which candidate it meant. Computed BEFORE
            # any node is created, because it decides which nodes are worth creating.
            ambiguous_mentions = {a.mention for a in outcome.ambiguous}
            ready_facts = [
                f
                for f in facts
                if f["source"] not in ambiguous_mentions and f["target"] not in ambiguous_mentions
            ]

            # The rest of the batch, now that ambiguity has decided which facts
            # exist. Deferred facts are never embedded, which is why this could
            # not have been part of the first pass.
            embedder.extend(
                [
                    embedding_text(f.get("source", ""), f.get("target", ""), f["fact"])
                    for f in ready_facts
                ]
                + [f["fact"] for f in ready_facts[:MAX_FACTS_CONSULTED]]
            )

            # A new entity is created only if some fact being written now actually
            # uses it, or if no fact mentions it at all - the caller asked for that
            # one directly, so honour it.
            #
            # Creating every new entity regardless left orphans. An entity whose
            # only facts are held back for ambiguity has nothing to connect to, and
            # if the caller never makes the follow-up call with entity_resolutions -
            # which nothing forces it to - the node stays unreachable forever. That
            # is not hypothetical: writing five dugout facts on 2026-09-07 returned
            # ambiguous_entities and edges_created: [], reported as "nothing was
            # written", and left "ECS secret resolution at task startup" behind. The
            # response says no edges; it never said it had made a node.
            #
            # Deferring costs nothing. The follow-up call carries the same entities,
            # so anything genuinely needed is created then, alongside the fact that
            # gives it an edge.
            # Within an episode that asserts facts, an entity no fact mentions
            # is noise and gets no node.
            #
            # Deferring the ambiguous case was the original fix and it left the
            # other half open: an entity listed in `entities` that NO fact
            # mentions was still created, because the excuse only covered ones a
            # held-back fact referenced. A caller that names four entities and
            # writes facts about three got a fourth node with no edges -
            # unreachable by query_memory, which searches facts, and present in
            # every pair the duplicate scanner considers from then on. Two such
            # nodes were in this store and one was made by the session that
            # found them. Nothing rescues them later either, because nothing
            # references them.
            #
            # An episode with NO facts at all is a different act and is honoured:
            # the call's whole content is "these entities exist", and a later
            # fact mentioning one of those names resolves onto it. Refusing that
            # would make the call a silent no-op.
            used_by_ready = {f["source"] for f in ready_facts} | {f["target"] for f in ready_facts}
            registration_only = not facts
            for name in outcome.new_entities:
                if not registration_only and name not in used_by_ready:
                    continue
                entity = entities_by_name[name]
                name_to_node_id[name] = _create_or_find_node(
                    conn, group_id, entity["name"], entity["type"], embedder
                )

            for event in outcome.audit_events:
                _write_audit_entry(
                    conn,
                    group_id,
                    session_id,
                    mutation_type="entity_resolved",
                    affected_node_id=event["node_id"],
                    resolution_detail=event["resolution_detail"],
                    summary=f"entity resolved: {event['resolution_detail']}",
                )
                if "append_alias" in event:
                    _append_alias(conn, event["node_id"], event["append_alias"])

            # Which relations this scope declared single-valued. Read once,
            # under the lock above, so a declaration cannot land between this
            # read and the writes that depend on it: `cardinality.declare`
            # takes the same lock. Empty for every scope that has declared
            # nothing, and then every fact below takes exactly the path it
            # took before the table existed.
            single_valued = cardinality.single_relations(conn, group_id)
            # And which names are another name for one of those, read under
            # the same lock for the same reason. A declaration lives on a
            # slot's canonical name; a fact written under an alias competes
            # with the live values under every name of its slot
            # (`graph/relation_alias.py`). Empty for every scope that has
            # declared none, and then `slot` below is `[relation]`.
            alias_map = relation_alias.aliases(conn, group_id)

            # Identities written by this call, by resolved node, and which
            # fact wrote each. `_validate` compared names; two names the
            # caller resolved onto one node meet only here (#311).
            written_here: dict[tuple, int] = {}
            fact_index = {id(f): i for i, f in enumerate(facts)}

            for fact in ready_facts:
                source_id = name_to_node_id[fact["source"]]
                target_id = name_to_node_id[fact["target"]]
                relation = fact["relation_type"]
                key = (str(source_id), str(target_id), relation)
                if key in written_here:
                    earlier = facts[written_here[key]]
                    if _content(earlier) != _content(fact):
                        raise InCallCollision(_collision_message(
                            written_here[key], fact_index[id(fact)], fact,
                            resolved=True,
                        ))
                else:
                    written_here[key] = fact_index[id(fact)]

                # The values this fact competes with.
                #
                # For an undeclared relation that is the one live edge with
                # this exact (source, target, relation), as it always was.
                #
                # For a single-valued relation it is every live edge with
                # this (source, relation) whatever its target, because the
                # target is the value and a different value is the whole
                # case. `existing_edge` is still the one on this exact
                # target, if there is one: it is what a restatement is
                # measured against, and it supersedes the way it always has.
                #
                # The key reads through an alias: the declaration that counts
                # is the canonical's, and the rivals are live values under any
                # name of the slot. `existing_edge` stays the exact (target,
                # name) row, the one `graph_edge_active_uniq` would refuse a
                # second of; the same target under another name of the slot
                # is a rival like any other value, and is retired.
                rivals: list[tuple[str, str, str, str | None, int]] = []
                slot = relation_alias.slot_names(
                    alias_map, relation_alias.canonical_of(alias_map, relation)
                )
                single = slot[0] in single_valued
                if single:
                    existing_edge = None
                    for value_id, value_name, edge in _find_live_values(
                        conn, group_id, source_id, slot
                    ):
                        if value_id == str(target_id) and value_name == relation:
                            existing_edge = edge
                        else:
                            rivals.append(edge)
                else:
                    existing_edge = _find_active_edge(
                        conn, group_id, source_id, target_id, relation
                    )

                # An exact restatement is a no-op, not a supersession. See
                # _restates: without this the store accumulates versions of one
                # sentence and the caller is billed for each.
                if existing_edge is not None and _restates(existing_edge, fact):
                    restated.append(existing_edge[0])
                    continue

                # Two times, and they are only the same instant by
                # default. `valid_from` is when the world started matching
                # this fact; `now` is when this store was told.
                became_true = fact.get("valid_from") or now

                # Valid time decides between two values, not arrival order.
                #
                # A rival that became true AFTER this fact did is the newer
                # value, however late this fact arrived: "Alice joined
                # Globex in June", then, told afterwards, "Alice joined Acme
                # in January". Retiring Globex on the strength of the second
                # write would make the store's current answer the older
                # employer. So a newer rival stays live, and this fact is
                # stored already closed at the moment the rival took over -
                # true from `became_true` until then, which is exactly what
                # the caller said.
                #
                # Strictly after. Two values with the same `t_valid` cannot
                # be ordered by valid time, so arrival order decides and the
                # later write wins, which is also what happens to every
                # write that does not backdate: they all carry `now`.
                #
                # Only across targets. A rewrite of the SAME value with an
                # earlier `valid_from` is a correction to one fact rather
                # than a contest between two, and keeps the behaviour it had:
                # the clamp below.
                newer = [edge for edge in rivals if edge[4] > became_true]
                retiring = [edge for edge in rivals if edge[4] <= became_true]
                if existing_edge is not None:
                    retiring.append(existing_edge)
                    # Back into the order `_find_live_values` returned.
                    retiring.sort(key=lambda edge: (edge[4], int(edge[0])))

                closes_at = overtaken_by = None
                if newer:
                    # `overtaken_by` is the value that is current and stays
                    # so. `closes_at` is when THIS fact stopped being the
                    # value, which is when the next other value began - and
                    # that may be a retired one sitting between this fact
                    # and the current value. `newer` is non-empty, so there
                    # is always at least the live one to find.
                    overtaken_by = newer[0]
                    closes_at = _next_value_after(
                        conn, group_id, source_id, target_id, slot,
                        became_true,
                    )
                    again = _find_closed_restatement(
                        conn, group_id, source_id, target_id, fact,
                        became_true, closes_at,
                    )
                    if again is not None and not retiring:
                        restated.append(again)
                        continue

                # Retire the original BEFORE writing its replacement, which
                # is the opposite of the order AGE needed. `graph_edge` has
                # `graph_edge_active_uniq`: UNIQUE (group_id, start_id,
                # end_id, relation_type) WHERE t_invalid IS NULL. A
                # supersession is by definition a second edge with that exact
                # tuple - `_find_active_edge` found the original by it - so
                # creating the replacement first puts two live edges of one
                # kind between one pair and the index refuses it. AGE carried
                # no such index, so this order was free to be wrong there.
                #
                # Each tuple already holds everything its audit entry needs,
                # so nothing is read after the retirement.
                for old in retiring:
                    # The predecessor stopped being true when its replacement
                    # started being true, and stopped being asserted now. The
                    # same instant for a plain supersession; different ones
                    # the moment the caller backdates, which is what
                    # transaction time is for.
                    #
                    # Clamped so a window can never close before it opened. A
                    # replacement backdated to before the predecessor was ever
                    # valid means the predecessor was never true - it was a
                    # mistake, not a change - and the honest record of that is
                    # a zero-length valid window with a transaction window
                    # saying this store believed it from then until now.
                    # Without the clamp the row says t_invalid < t_valid,
                    # which every as-of predicate in the read path would read
                    # as "live at no instant whatsoever" by accident rather
                    # than by statement.
                    #
                    # That clamp is for `existing_edge`, the same value
                    # rewritten, and it is left exactly as it was.
                    #
                    # A RIVAL is a different value, and a zero-length window
                    # is the wrong record of one. It says the value was never
                    # true, when what happened is that it was true and was
                    # replaced within the second: two writes inside one
                    # second, or two values of one relation in one episode.
                    # `t_valid` is whole seconds, so those tie, and a rival
                    # closed at `became_true` would have `t_invalid ==
                    # t_valid` and be invisible to every as-of read ever
                    # taken - it would not retire, it would vanish. So a
                    # rival is closed strictly after it opened, which is
                    # merge.py's rule for the same reason.
                    #
                    # The cost is stated rather than hidden: when the two do
                    # tie, both are true for that one second, and an `as_of`
                    # read at exactly that instant returns both. Refusing a
                    # second value in one episode was the alternative and
                    # does not cover two episodes in one second, which is
                    # the common case; a second of overlap that is visible
                    # is better than a fact that silently never existed.
                    if old is existing_edge:
                        stopped_being_true = max(became_true, old[4])
                    else:
                        stopped_being_true = max(became_true, old[4] + 1)
                    _invalidate_edge(conn, old[0], stopped_being_true, now)

                # A retired value whose window runs across this fact's
                # start ends there. Only for a single-valued relation, and a
                # no-op unless the fact landed inside recorded history.
                shortened: list[tuple[str, str]] = []
                if single:
                    shortened = _close_overlapped(
                        conn, group_id, source_id, target_id, slot,
                        became_true,
                    )

                new_edge_id = _create_edge(
                    conn, group_id, source_id, target_id, fact, session_id,
                    episode_id, became_true, now, embedder, project, agent_id,
                )
                edges_created.append(new_edge_id)
                created_on.append(
                    (str(new_edge_id), str(source_id), fact["source"], relation)
                )

                if closes_at is not None:
                    # Closed in both times, by the function every other
                    # retirement goes through. Valid time: true until the
                    # newer value took over. Transaction time: `t_expired`
                    # is `now`, the same instant as `t_created`, because
                    # this store never asserted the fact as current - and a
                    # NULL there would have every `known_at` read return it
                    # beside the value that replaced it, for ever, which is
                    # two live values of a single-valued relation by another
                    # route. merge.py's `_retire_collisions` says the same of
                    # a retirement that moves only the valid window.
                    _invalidate_edge(conn, new_edge_id, closes_at, now)
                    backdated.append({
                        "fact_id": new_edge_id,
                        "fact": fact["fact"],
                        "valid_until": closes_at,
                        "current_fact_id": overtaken_by[0],
                        "current": overtaken_by[1],
                    })

                for old in retiring:
                    old_edge_id, old_fact_text = old[0], old[1]
                    entry = {
                        "fact_id": old_edge_id,
                        "replaced": old_fact_text,
                        "with": fact["fact"],
                    }
                    summary = f"invalidated {old_fact_text!r}, superseded by {fact['fact']!r}"
                    if old is not existing_edge:
                        # A retirement across targets. Said in both places a
                        # reader looks. The response, because a caller that
                        # wrote a NEW fact and got an old one retired needs
                        # to know that was the rule and not a collision. The
                        # audit row, because `t_invalid` is outside the
                        # attestation digest: nothing else records that this
                        # fact was retired, by what, or what it said.
                        entry["cardinality"] = cardinality.SINGLE
                        summary += (
                            f": {relation!r} is declared single-valued in this "
                            f"scope, and this was the value it held"
                            if slot[0] == relation else
                            f": {relation!r} is another name for {slot[0]!r}, "
                            f"which is declared single-valued in this scope, "
                            f"and this was the value it held"
                        )
                    superseded.append(entry)
                    _write_audit_entry(
                        conn,
                        group_id,
                        session_id,
                        mutation_type="fact_superseded",
                        affected_edge_ids=[old_edge_id, new_edge_id],
                        before_fact=old_fact_text,
                        after_fact=fact["fact"],
                        summary=summary,
                    )
                for short_id, short_text in shortened:
                    # `invalidated`, not `fact_superseded`: the fact was
                    # already retired and is in no `superseded` list. What
                    # changed is when it stopped being true, and this row is
                    # the only record that the window was ever longer.
                    history_rewritten = True
                    _write_audit_entry(
                        conn,
                        group_id,
                        session_id,
                        mutation_type="invalidated",
                        affected_edge_ids=[short_id, new_edge_id],
                        before_fact=short_text,
                        after_fact=fact["fact"],
                        summary=(
                            f"{short_text!r} now ends when {fact['fact']!r} "
                            f"began: both were recorded as values of "
                            f"single-valued {slot[0]!r} over the same time"
                        ),
                    )
                if closes_at is not None:
                    _write_audit_entry(
                        conn,
                        group_id,
                        session_id,
                        mutation_type="created",
                        affected_edge_ids=[new_edge_id],
                        summary=(
                            f"created already closed: {fact['fact']!r} is older "
                            f"than the current value of single-valued "
                            f"{slot[0]!r}, {overtaken_by[1]!r}, which stays live"
                        ),
                    )
                elif not retiring:
                    _write_audit_entry(
                        conn,
                        group_id,
                        session_id,
                        mutation_type="created",
                        affected_edge_ids=[new_edge_id],
                        summary=f"created: {fact['fact']}",
                    )

            # The graph moved, so the CSR any reader holds is stale. One
            # call per episode rather than one per fact: a bump between two
            # facts of the same episode would invalidate a reader's segment
            # over a graph that is still being written.
            graph_epoch.bump_epoch(conn, group_id)

            # Chain every fact this episode wrote into the scope's
            # attestation, so nothing can change its text, its endpoints or
            # its author later without that being visible. In creation order,
            # because the digests form a chain and the order is part of it.
            #
            # After the writes above and not inside them: the digest covers
            # what was actually stored, read back from the tables every
            # reader serves from. `_create_edge` says why it cannot be done
            # per fact.
            for new_edge_id in edges_created:
                attestation.attest(conn, group_id, new_edge_id)

            if call_count == ONBOARDING_NUDGE_AT_COUNT:
                digest_result = query_memory(conn, group_id, None, 5, embedder, digest=True)
                onboarding_sample = digest_result.get("facts")

    except (ResolutionError, InCallCollision) as e:
        # Raised inside the transaction, which therefore rolls back: a bad
        # resolved_to loses the whole episode rather than attaching some of
        # its facts to the wrong entity, which is the failure being fixed.
        # Comes out as the same {"error"} shape every other refusal uses.
        log_write_episode(
            _logger, group_id, session_id, len(entities), len(facts), 0, 0,
            (time.perf_counter() - start) * 1000, error=str(e),
            stored=False, not_stored="refused",
        )
        return _refused(str(e))

    result = {
        "edges_created": edges_created,
        "superseded": superseded,
        "restated": restated,
        "ambiguous_entities": [
            {
                "mention": a.mention,
                "candidates": [
                    {"node_id": c.node_id, "name": c.name, "similarity": c.similarity}
                    for c in a.candidates
                ],
            }
            for a in outcome.ambiguous
        ],
    }
    if backdated:
        # Absent unless it happened, so the response an undeclared relation
        # gets has the keys it always had.
        result["backdated"] = backdated
    if onboarding_sample is not None:
        result["onboarding_sample"] = onboarding_sample
    _not_stored(result)

    # Logged after _not_stored, not before, because the whole point of the
    # two new fields is the verdict and that is where it is decided.
    log_write_episode(
        _logger, group_id, session_id, len(entities), len(facts),
        len(edges_created), len(outcome.ambiguous), (time.perf_counter() - start) * 1000,
        stored=result.get("stored"), not_stored=result.get("not_stored"),
    )

    # Computed after the transaction commits, and never inside it: this is
    # advice about the next episode, and a failure to produce it must not cost
    # the episode that was already written.
    if edges_created and ready_facts:
        try:
            # The bare fact text, not embedding_text: stored vectors carry
            # "<source> <target>. <fact>", so querying with the sentence alone
            # is the eval's `prose` shape, which measures R@1 0.949 and MRR
            # 0.970 on this store - the best-performing configuration of any
            # retrieval channel here, and the one that cannot leak through the
            # entity names.
            related = related_entities(
                conn, group_id, [embedder.embed(f["fact"]) for f in ready_facts[:MAX_FACTS_CONSULTED]],
                written_node_ids=[str(v) for v in name_to_node_id.values()],
            )
        except Exception:
            # Nothing here is load-bearing. A store mid-migration, an embedder
            # that just lost its model, a Cypher shape an older AGE dislikes -
            # none of them is a reason to make a successful write look failed.
            _logger.debug("related_entities_failed", exc_info=True)
            related = []
        if related:
            result["related_entities"] = related

    # The same terms as related_entities above: after the commit, advice
    # only, and a failure costs the advice and never the write. Absent
    # unless there is something to say, so a writer that keeps to its
    # subjects' existing names gets the response it always got.
    if created_on:
        try:
            hints = relation_hint.relation_hints(conn, group_id, created_on)
        except Exception:
            _logger.debug("relation_hints_failed", exc_info=True)
            hints = []
        if hints:
            result["relation_hints"] = {
                "note": relation_hint.GUIDANCE,
                "subjects": hints,
            }

    # Keep this scope's Echo Index segment current, if there is one and the
    # index is switched on. After the commit, never inside it: a segment is a
    # file and a file does not roll back, so an aborted transaction would
    # leave one describing facts the database no longer has. Every failure is
    # swallowed - a stale segment still answers correctly through the delta,
    # and losing a durable write to an index rebuild would be the far worse
    # trade. See index/maintain.py for why the trigger is drift and not age.
    #
    # One exception to "a stale segment still answers correctly", and it is
    # handled first. Shortening the window of an already retired fact is the
    # one change the delta has no way to see, so the segment is discarded
    # and reads take the SQL path until the line below, or an operator,
    # builds another. See `index_maintain.discard_quietly`.
    if history_rewritten:
        index_maintain.discard_quietly(group_id)
    index_maintain.rebuild_if_due_quietly(conn, group_id)
    return result
