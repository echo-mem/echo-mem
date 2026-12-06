"""Reading through Echo Index without going stale.

A segment is a snapshot. Postgres keeps moving. This module is the join
between them, and it exists because the obvious version of that join is
wrong in a way that does not show up in testing.

The trap
--------
The obvious delta is "facts written since the watermark": take the segment's
answer, add anything newer, done. That handles a fact being *added*.

It does not handle a fact being *superseded*. Supersession does not write a
new row with a new `t_valid` and leave the old one alone - it sets `t_invalid`
on a row that already exists. That row is in the segment, recorded as live,
because it was live when the segment was built. Its `t_valid` is old, so a
delta keyed on `t_valid` never looks at it. The result is a retracted fact
that keeps being returned, indefinitely, until something unrelated triggers a
rebuild.

That is the worst possible failure for this project specifically: bitemporal
supersession is the thing echo-mem does that competitors do not, and a stale
index would silently turn it off while every test about *writing* a
supersession kept passing.

So the delta has two halves, not one:

    additions     t_valid   > watermark   -> in Postgres, missing from the segment
    suppressions  t_invalid > watermark   -> in the segment as live, actually dead

When the segment is enough
--------------------------
Both halves only matter for the window after the watermark, which gives a
clean rule:

    as_of <= watermark   ->  the segment alone is exact, no query needed
    otherwise            ->  union additions, subtract suppressions

The first case is worth stating because it is not an optimisation, it is a
proof. A fact superseded at time T only differs from the segment for queries
asking about a moment at or after T, and T is later than the watermark by
construction. An as-of read into the past therefore needs no delta at all,
and historical reads are exactly the ones a hot store would otherwise make
expensive.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import numpy as np

from echo_memory.index.vector import DEFAULT_MAX_SCAN, EchoIndexError, Hit, ScopeIndex

GRAPH: Final = "echo_memory"

# Facts added since the watermark. Scored in SQL, because the set is small -
# one build interval's worth of writes - and pulling the vectors out to score
# them here would cost more than the distance operator does.
# Note three things this query does NOT do, each worth a round trip or more.
#
# It does not take the query vector. The caller already holds it, so sending
# it was 384 floats serialised to text and parsed back - twice, once for the
# score and once for the ORDER BY. Scoring the returned rows in numpy costs
# microseconds and sends nothing. Measured: the query fell from 0.942 ms to
# well under the round trip once the parameter went.
#
# It does not ORDER BY distance, for the same reason: the ranking happens
# where the vector already is. The LIMIT still bounds the work.
#
# It does not need `search_path`. `OPERATOR(ag_catalog.=)` names the graphid
# equality operator explicitly, so the join resolves whatever the session is
# set to - which lets the whole read drop its transaction and its SET LOCAL,
# together 0.549 ms of round trips on every query.
_ADDITIONS_SQL: Final = f"""
    SELECT fe.edge_id::text::bigint, fe.embedding
      FROM public.fact_embedding fe
      JOIN {GRAPH}."FACT" f ON f.id OPERATOR(ag_catalog.=) fe.edge_id
     WHERE fe.group_id = %s
       AND (f.properties OPERATOR(ag_catalog.->>) '"t_valid"'::ag_catalog.agtype)::bigint > %s
       AND (f.properties OPERATOR(ag_catalog.->>) '"t_valid"'::ag_catalog.agtype)::bigint <= %s
       AND ((f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype) IS NULL
            OR (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype)::bigint > %s)
     LIMIT %s
"""

# Facts the segment believes are live and that have since been superseded.
# Only ids are needed: these are being removed from a ranking, not added to
# one, so their score is irrelevant.
# One query, not two.
#
# Both halves of the delta are reads against the same table, and each cost a
# network round trip - 0.246 ms on a loopback connection, which after the
# index in migration 0040 was MORE than either query's execution. The round
# trip was the cost, so the fix is to stop paying it twice.
#
# `kind` tags which half a row came from. The additions arm carries its
# embedding and the suppressions arm does not, so the column is NULL there;
# a suppression is being removed from a ranking rather than added to one and
# its score is irrelevant.
#
# The LIMIT belongs to the additions arm alone, which is why it is a CTE
# rather than a UNION with one LIMIT over the whole thing: bounding the two
# together would let a burst of retractions crowd out the additions and
# silently shorten the result.
_DELTA_SQL: Final = f"""
    WITH additions AS (
        SELECT fe.edge_id::text::bigint AS edge_id, fe.embedding AS embedding
          FROM public.fact_embedding fe
          JOIN {GRAPH}."FACT" f ON f.id OPERATOR(ag_catalog.=) fe.edge_id
         WHERE fe.group_id = %s
           AND (f.properties OPERATOR(ag_catalog.->>) '"t_valid"'::ag_catalog.agtype)::bigint > %s
           AND (f.properties OPERATOR(ag_catalog.->>) '"t_valid"'::ag_catalog.agtype)::bigint <= %s
           AND ((f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype) IS NULL
                OR (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype)::bigint > %s)
         LIMIT %s
    ), suppressions AS (
        SELECT fe.edge_id::text::bigint AS edge_id, NULL::public.vector AS embedding
          FROM public.fact_embedding fe
          JOIN {GRAPH}."FACT" f ON f.id OPERATOR(ag_catalog.=) fe.edge_id
         WHERE fe.group_id = %s
           AND (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype) IS NOT NULL
           AND (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype)::bigint > %s
           AND (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype)::bigint <= %s
    )
    SELECT 'a' AS kind, edge_id, embedding FROM additions
    UNION ALL
    SELECT 's' AS kind, edge_id, embedding FROM suppressions
"""


_SUPPRESSIONS_SQL: Final = f"""
    SELECT fe.edge_id::text::bigint
      FROM public.fact_embedding fe
      JOIN {GRAPH}."FACT" f ON f.id OPERATOR(ag_catalog.=) fe.edge_id
     WHERE fe.group_id = %s
       AND (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype) IS NOT NULL
       AND (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype)::bigint > %s
       AND (f.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype)::bigint <= %s
"""

# How much deeper than `limit` the segment is asked to go before the delta is
# applied. Suppressions remove rows from the segment's answer, so asking for
# exactly `limit` and then deleting two of them returns a short list. The
# over-fetch has to cover however many of the top `limit` could have been
# retracted since the build, and a build interval's worth of retractions is
# far below this in every scope measured.
OVERFETCH: Final = 64


def _score(raw: object, query: np.ndarray) -> float:
    """Cosine of one stored embedding against the query, done here.

    `pgvector.Vector` does not satisfy the array protocol, so `np.asarray` on
    one raises rather than converting - a list-based fixture passes while the
    type production returns does not, which is a mistake this project has
    already made once in `build._as_vector`.
    """
    if hasattr(raw, "to_numpy"):
        vec = np.asarray(raw.to_numpy(), dtype=np.float32)
    elif isinstance(raw, str):
        vec = np.fromstring(raw.strip().lstrip("[").rstrip("]"), sep=",", dtype=np.float32)
    else:
        vec = np.asarray(raw, dtype=np.float32)
    return float(vec @ query)


def _set_search_path(conn) -> None:
    """`f.id = fe.edge_id` compares graphids and that operator lives in
    ag_catalog. Without it the join fails as 'operator does not exist', which
    reads like a broken install rather than a missing setting."""
    conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')


def scoped_search(
    conn,
    root: Path,
    group_id: str,
    query: np.ndarray,
    limit: int,
    *,
    now: int,
    as_of: int | None = None,
    floor: float | None = None,
    only: np.ndarray | None = None,
    max_scan: int = DEFAULT_MAX_SCAN,
) -> list[Hit] | None:
    """The nearest `limit` live facts, best first, or None if unavailable.

    None means this scope has no segment yet, which is the normal state
    between a scope's first write and its first build. The caller falls back
    to the SQL path; it is not an error and must not be treated as one.

    `now` is passed in rather than read from the clock here so that a caller
    can make one read reproducible across both halves. A delta that samples
    the clock twice can include a fact in the additions that the suppressions
    pass has already moved past.
    """
    idx = ScopeIndex.open(root, group_id)
    if idx is None:
        return None

    try:
        moment = now if as_of is None else as_of
        fresh = moment <= idx.watermark

        # The segment alone, over-fetched unless it is already exact, because
        # suppressions shorten the list after the fact.
        depth = limit if fresh else limit + OVERFETCH
        hits = idx.search(
            query, depth, as_of=as_of, floor=floor, only=only, max_scan=max_scan,
        )

        if fresh:
            return hits[:limit]

        # No transaction and no SET LOCAL. Both queries are reads, neither
        # needs the other's snapshot, and the operators are explicitly
        # qualified so the session's search_path is irrelevant. That is two
        # round trips removed from every read.
        rows = conn.execute(
            _DELTA_SQL,
            (group_id, idx.watermark, moment, moment, depth,
             group_id, idx.watermark, moment),
        ).fetchall()
        dead = {int(e) for kind, e, _ in rows if kind == "s"}
        added = [
            Hit(edge_id=int(e), score=_score(vec, query))
            for kind, e, vec in rows
            if kind == "a"
        ]
    finally:
        idx.close()

    merged = [h for h in hits if h.edge_id not in dead]
    if added:
        seen = {h.edge_id for h in merged}
        merged.extend(h for h in added if h.edge_id not in seen)
        if floor is not None:
            merged = [h for h in merged if h.score >= floor]
        if only is not None:
            keep = set(only.tolist())
            merged = [h for h in merged if h.edge_id in keep]
        # Re-rank the union by the same key the segment used, so a fact that
        # arrived through the delta is ordered against the rest rather than
        # appended behind it.
        merged.sort(key=lambda h: (-h.score, h.edge_id))

    return merged[:limit]


def delta_size(conn, root: Path, group_id: str, *, now: int) -> tuple[int, int]:
    """How many facts a read actually has to patch in, and how many out.

    Operational rather than functional: a growing delta is the signal that a
    scope wants rebuilding, and it is the number worth alerting on, because it
    degrades quietly. Nothing breaks as a delta grows - reads stay correct -
    they just stop being the single BLAS call the design is for.

    The additions count is of rows MISSING from the segment, not of rows newer
    than the watermark. Those differ, and only the first is actionable: the
    watermark is backdated by `WATERMARK_LAG` on purpose, so immediately after
    a build every fact written in the preceding minute is newer than the
    watermark while also being in the segment. Counting those would make a
    freshly built scope report a delta of its own last minute's writes, which
    is an alert that fires on success.
    """
    idx = ScopeIndex.open(root, group_id)
    if idx is None:
        return (0, 0)
    try:
        held = set(idx.edge_ids.tolist())
        with conn.transaction():
            _set_search_path(conn)
            candidates = conn.execute(
                f"""SELECT fe.edge_id::text::bigint
                      FROM public.fact_embedding fe
                      JOIN {GRAPH}."FACT" f ON f.id = fe.edge_id
                     WHERE fe.group_id = %s
                       AND (f.properties ->> '"t_valid"'::agtype)::bigint > %s""",
                (group_id, idx.watermark),
            ).fetchall()
            sups = conn.execute(
                _SUPPRESSIONS_SQL.replace(
                    "SELECT fe.edge_id::text::bigint", "SELECT count(*)",
                ),
                (group_id, idx.watermark, now),
            ).fetchone()[0]
        adds = sum(1 for (e,) in candidates if int(e) not in held)
        return (adds, int(sups))
    finally:
        idx.close()


__all__ = ["OVERFETCH", "EchoIndexError", "delta_size", "scoped_search"]
