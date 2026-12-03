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
_ADDITIONS_SQL: Final = f"""
    SELECT fe.edge_id::text::bigint, -(fe.embedding <#> %s::vector) AS score
      FROM public.fact_embedding fe
      JOIN {GRAPH}."FACT" f ON f.id = fe.edge_id
     WHERE fe.group_id = %s
       AND (f.properties ->> '"t_valid"'::agtype)::bigint > %s
       AND (f.properties ->> '"t_valid"'::agtype)::bigint <= %s
       AND ((f.properties ->> '"t_invalid"'::agtype) IS NULL
            OR (f.properties ->> '"t_invalid"'::agtype)::bigint > %s)
     ORDER BY fe.embedding <#> %s::vector
     LIMIT %s
"""

# Facts the segment believes are live and that have since been superseded.
# Only ids are needed: these are being removed from a ranking, not added to
# one, so their score is irrelevant.
_SUPPRESSIONS_SQL: Final = f"""
    SELECT fe.edge_id::text::bigint
      FROM public.fact_embedding fe
      JOIN {GRAPH}."FACT" f ON f.id = fe.edge_id
     WHERE fe.group_id = %s
       AND (f.properties ->> '"t_invalid"'::agtype) IS NOT NULL
       AND (f.properties ->> '"t_invalid"'::agtype)::bigint > %s
       AND (f.properties ->> '"t_invalid"'::agtype)::bigint <= %s
"""

# How much deeper than `limit` the segment is asked to go before the delta is
# applied. Suppressions remove rows from the segment's answer, so asking for
# exactly `limit` and then deleting two of them returns a short list. The
# over-fetch has to cover however many of the top `limit` could have been
# retracted since the build, and a build interval's worth of retractions is
# far below this in every scope measured.
OVERFETCH: Final = 64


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

        with conn.transaction():
            _set_search_path(conn)
            q = query.tolist()
            dead = {
                int(r[0]) for r in conn.execute(
                    _SUPPRESSIONS_SQL, (group_id, idx.watermark, moment),
                ).fetchall()
            }
            added = [
                Hit(edge_id=int(e), score=float(s))
                for e, s in conn.execute(
                    _ADDITIONS_SQL,
                    (q, group_id, idx.watermark, moment, moment, q, depth),
                ).fetchall()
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
