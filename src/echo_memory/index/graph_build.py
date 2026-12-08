"""Building Echo Graph segments from Postgres.

A CSR is a projection of `public.graph_node` and `public.graph_edge`, exactly
as an Echo Index segment is a projection of `fact_embedding`. Nothing here is
the only copy of anything, which is the property that makes the structure safe
to adopt: every failure below resolves to "rebuild the scope", never to
"restore from backup".

Those two tables are not the system of record yet, and the difference matters
when reading the rest of this file. Migration 0039 backfills them from AGE
once and deliberately leaves the write path alone, so a fact written after the
backfill is in AGE and not in them. AGE remains authoritative until the
readers have moved one at a time, each with its own parity test, and
`DROP EXTENSION age` is the migration after all of them.

The practical consequence is upstream of everything here: a CSR built from a
table that has stopped tracking its source is exact only for reads at or
before its watermark, and `graph_reader` enforces that by refusing anything
later. So the structure is correct, and on a live store it is also mostly
unused - `fresh_as_of` is false for a current time read, and the caller falls
back to SQL. That is the intended state for this change and not a defect, but
it does mean a speedup measured here is not yet a speedup a customer sees.

The read is one REPEATABLE READ transaction, so the nodes and the edges come
from a single consistent snapshot. Mixing snapshots across those two queries
is not a theoretical hazard for a CSR the way it is for a ranking - an edge
read after a node that was not there when the nodes were read has an endpoint
that does not resolve, and the builder would refuse the whole scope over a
race rather than over a defect.

What is NOT needed here, and is worth noticing
----------------------------------------------
No `LOAD 'age'`, no `SET search_path = ag_catalog, ...`, no `::text::bigint`
round trip through `graphid`. `build.py` needed all three when it joined AGE's
label table: `f.id = fe.edge_id` compared two graphids and that operator lives
in ag_catalog, a hazard this project has been caught by twice in migrations.
These are plain bigint columns in `public`, so the whole class is absent -
which is one of the quieter arguments for 0039, and `build.py` has since lost
its SET LOCAL to the same move.

Staleness, and why it is not patched
------------------------------------
A segment is exact up to its watermark. Echo Index answers staleness by
unioning in the additions and subtracting the retractions, and the result is
exact. A traversal cannot be patched that way: one edge written after the
watermark can connect two components, so a chain that does not exist in the
segment exists in Postgres, and no post-filter invents it.

So `delta` is a signal, not a repair. It reports exactly what has changed
since the build, and the two honest responses are to rebuild the scope or to
fall back to SQL for that read. Reporting it precisely rather than
approximately is why it compares id sets rather than timestamps: a fact
erased by `erasure.erase()` leaves no timestamp behind to notice it by, and a
delta keyed on `t_valid` would never see a deletion at all.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import numpy as np

from echo_graph.csr import (
    HINT_CODES,
    HINT_NONE,
    GraphBuildError,
    GraphManifest,
    ScopeGraph,
    publish_graph,
)
from echo_index.format import T_OPEN
from echo_memory.graph import epoch as graph_epoch
from echo_memory.index.build import CONFIDENCE_WEIGHT, DEFAULT_CONFIDENCE, WATERMARK_LAG

# Rows per fetch. A graph row is a handful of bigints rather than a 1.6 KB
# vector, so this is larger than the index's batch for the same memory in
# flight.
FETCH_BATCH: Final = 16_384

_NODES_SQL: Final = """
    SELECT node_id
      FROM public.graph_node
     WHERE group_id = %s
     ORDER BY node_id
"""

_EDGES_SQL: Final = """
    SELECT edge_id, start_id, end_id, t_valid, t_invalid, causal_hint, confidence
      FROM public.graph_edge
     WHERE group_id = %s
     ORDER BY edge_id
"""

_SCOPES_SQL: Final = """
    SELECT group_id, count(*) FROM public.graph_edge GROUP BY group_id
"""

_DELTA_SQL: Final = """
    SELECT edge_id, t_invalid
      FROM public.graph_edge
     WHERE group_id = %s
"""


def _hint_code(raw: str | None) -> int:
    """`causal_hint` as the int8 the payload array stores.

    An unrecognised hint is refused rather than folded into an "other" code.
    The vocabulary is closed (`write_episode.VALID_CAUSAL_HINTS`) and enforced
    on the write path, so a value outside it means a row was written past that
    path - and the two ways to carry it are both worse than stopping: folding
    makes a traversal report a hint string the store does not contain, and
    dropping it to NULL removes the edge from every authored channel silently.
    """
    if raw is None:
        return HINT_NONE
    try:
        return HINT_CODES[raw]
    except KeyError:
        raise GraphBuildError(
            f"causal_hint {raw!r} is not one of {sorted(HINT_CODES)}. The CSR "
            "stores it as a fixed code; extend HINT_CODES (which is a format "
            "change) or fix the row."
        ) from None


def build_graph_scope(
    conn,
    root: Path,
    group_id: str,
    *,
    watermark: int | None = None,
) -> GraphManifest:
    """Project one scope's graph into a new segment and make it current.

    The watermark is recorded deliberately BEHIND the snapshot by
    `WATERMARK_LAG`, for the reason `build.py` spells out: a write that began
    before the snapshot and commits after it has a `t_valid` earlier than the
    snapshot time and is invisible to it, so a watermark at the snapshot time
    would put that edge in neither the segment nor the window after it.

    The watermark is no longer what decides whether a read may use the result.
    It cannot be: it is a moment, and a reader asking about NOW is always
    after it, so a moment-based freshness test refuses every current-time
    traversal forever. Measured before this changed - the CSR was consulted
    94 times across this project's own trace tests and served 0.

    `source_version` is the epoch from `graph.mirror`, read INSIDE the
    snapshot below so that it describes exactly the rows projected into the
    segment and not a later state. Reading it before the transaction would
    record a version older than the data; reading it after would record one
    newer, and a version newer than the data is the dangerous direction - a
    reader would believe a stale segment current.
    """
    if watermark is None:
        watermark = int(time.time()) - WATERMARK_LAG

    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        source_version = graph_epoch.current_epoch(conn, group_id)
        node_rows = conn.execute(_NODES_SQL, (group_id,)).fetchall()
        node_ids = np.asarray([int(r[0]) for r in node_rows], dtype=np.int64)

        edge_ids: list[int] = []
        src: list[int] = []
        dst: list[int] = []
        t_valid: list[int] = []
        t_invalid: list[int] = []
        hint: list[int] = []
        conf: list[float] = []

        cur = conn.execute(_EDGES_SQL, (group_id,))
        while rows := cur.fetchmany(FETCH_BATCH):
            for eid, start, end, tv, ti, raw_hint, confidence in rows:
                a = _local(node_ids, int(start), group_id, int(eid), "start_id")
                b = _local(node_ids, int(end), group_id, int(eid), "end_id")
                edge_ids.append(int(eid))
                src.append(a)
                dst.append(b)
                # `graph_edge.t_valid` is NOT NULL, so the coalesce is for the
                # shape of the data rather than for the schema: an edge with
                # no start time is valid from the beginning of time, which is
                # what a missing t_valid has always meant here, and not
                # invalid - which is what `int(None)` would become.
                t_valid.append(0 if tv is None else int(tv))
                # NULL means "not superseded". T_OPEN is the fixed-width
                # spelling, and `live()` tests it as its own clause rather
                # than relying on the comparison, because they are not the
                # same thing at as_of = T_OPEN.
                t_invalid.append(T_OPEN if ti is None else int(ti))
                hint.append(_hint_code(raw_hint))
                # No `.strip('"')` here, unlike `build.py`. That strip exists
                # because its value comes through an agtype projection that
                # can arrive JSON-encoded; this is a plain text column, so a
                # strip would be removing quotes that are part of the value
                # if one ever had them.
                conf.append(CONFIDENCE_WEIGHT.get(confidence, DEFAULT_CONFIDENCE))

    return publish_graph(
        root,
        group_id,
        node_ids=node_ids,
        edge_ids=np.asarray(edge_ids, dtype=np.int64),
        src=np.asarray(src, dtype=np.int32),
        dst=np.asarray(dst, dtype=np.int32),
        t_valid=np.asarray(t_valid, dtype=np.int64),
        t_invalid=np.asarray(t_invalid, dtype=np.int64),
        hint=np.asarray(hint, dtype=np.int8),
        conf=np.asarray(conf, dtype=np.float32),
        watermark=watermark,
        source_version=source_version,
    )


def _local(node_ids: np.ndarray, node_id: int, group_id: str, edge_id: int, end: str) -> int:
    """This scope's local index for an endpoint, or a refusal.

    An endpoint outside the scope's node set is not a row to skip. It is
    either a cross-scope edge - which `write_episode` forbids by checking
    both endpoints against the group before it creates one - or a dangling
    reference left by something that deleted a node without its edges.
    Building a CSR over it would mean inventing a node, and a traversal that
    walks into an invented node answers with structure nobody wrote.
    """
    pos = int(np.searchsorted(node_ids, node_id))
    if pos < node_ids.size and int(node_ids[pos]) == node_id:
        return pos
    raise GraphBuildError(
        f"edge {edge_id} in scope {group_id!r} has {end}={node_id}, which is "
        "not a node in this scope. That is a cross-scope edge or a dangling "
        "endpoint, and either way it is a defect in the store rather than "
        "something an index should paper over."
    )


def graph_scopes(conn) -> list[tuple[str, int]]:
    """Every scope with edges, with its size, largest first - so a build that
    is going to hit a ceiling hits it early rather than after an hour of small
    scopes."""
    rows = conn.execute(_SCOPES_SQL).fetchall()
    return sorted(((str(g), int(n)) for g, n in rows), key=lambda r: -r[1])


def build_all_graphs(conn, root: Path) -> list[GraphManifest]:
    """Project every scope. Returns one manifest per scope built."""
    return [build_graph_scope(conn, root, group_id) for group_id, _ in graph_scopes(conn)]


@dataclass(frozen=True, slots=True)
class GraphDelta:
    """How far a scope's CSR has drifted from Postgres.

    Operational rather than functional. Nothing here is applied to a read -
    see the module docstring for why a traversal cannot be patched - so these
    numbers answer one question: is this segment still the thing to read.
    """

    added: int        # edges in Postgres that the segment does not hold
    removed: int      # edges the segment holds that Postgres no longer has
    retracted: int    # edges the segment calls live that are now superseded

    @property
    def total(self) -> int:
        return self.added + self.removed + self.retracted

    @property
    def is_empty(self) -> bool:
        return self.total == 0


def delta(conn, root: Path, group_id: str, *, now: int) -> GraphDelta:
    """What has changed in this scope since its segment was built.

    Compares id sets rather than timestamps, which costs one bigint column per
    edge and buys the two cases a timestamp window cannot see: an erasure,
    which leaves no trace in `t_valid`, and a rebuild whose watermark is
    backdated by `WATERMARK_LAG`, which would otherwise report every write of
    the preceding minute as drift - an alert that fires on success.

    A scope with no segment reports nothing changed, because nothing is being
    read through a structure that does not exist.
    """
    graph = ScopeGraph.open(root, group_id)
    if graph is None:
        return GraphDelta(0, 0, 0)
    try:
        held = {int(e) for e in graph.edge_ids.tolist()}
        live_in_segment = {
            int(e) for e, is_live in zip(
                graph.edge_ids.tolist(), graph.live().tolist(), strict=True
            ) if is_live
        }
        rows = conn.execute(_DELTA_SQL, (group_id,)).fetchall()
    finally:
        graph.close()

    present: set[int] = set()
    retracted = 0
    for raw_id, t_invalid in rows:
        edge = int(raw_id)
        present.add(edge)
        if edge in live_in_segment and t_invalid is not None and int(t_invalid) <= now:
            retracted += 1
    return GraphDelta(
        added=len(present - held),
        removed=len(held - present),
        retracted=retracted,
    )


__all__ = [
    "FETCH_BATCH",
    "GraphBuildError",
    "GraphDelta",
    "build_all_graphs",
    "build_graph_scope",
    "delta",
    "graph_scopes",
]
