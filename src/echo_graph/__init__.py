"""echo-graph: exact adjacency over memory-mapped, per-scope CSR segments.

For bounded traversal inside one partition, where the alternative is one
database round trip per hop.

    from echo_graph import ScopeGraph

    with ScopeGraph.open(root, "my-scope") as g:
        if g.fresh_as_of(now):
            neighbours = g.step([node_id], upstream=False, moment=now)

Why a CSR rather than an index on an edge table
-----------------------------------------------
Variable-length traversal done through a database runs one query per hop, and
each one re-reads the edge set, re-applies the validity predicate over the
whole scope and re-sorts. A compressed sparse row over one scope answers a hop
by slicing one array: no plan, no join, no predicate the index cannot see, and
no round trip.

The measurement that motivated it: the same question answered through Apache
AGE's Cypher planned as a sequential scan at 3.75 ms, and as an index-only
scan against a plain table at 0.026 ms. This takes that one step further for
reads shaped like traversal rather than like lookup.

Layout
------
Dense local indices throughout. Nodes are numbered 0..n_nodes-1 in ascending
external id order, edges 0..n_edges-1 in ascending external id order.

    node_ids   int64[n_nodes]      external node id, ascending
    indptr     int64[n_nodes+1]    CSR row offsets into the incidence arrays
    indices    int32[2*n_edges]    the OTHER endpoint, as a local node index
    inc_edge   int32[2*n_edges]    which edge this incidence slot came from
    edge_ids   int64[n_edges]      external edge id, ascending
    src        int32[n_edges]      local node index of start
    dst        int32[n_edges]      local node index of end
    t_valid    int64[n_edges]
    t_invalid  int64[n_edges]      T_OPEN for "still valid", never NULL
    conf       float32[n_edges]

Freshness is all or nothing
---------------------------
A ranking can be reconciled against a source row by row. A traversal cannot:
an edge written since the build *creates* a path rather than reordering one,
and no post-filter invents it. So a reader checks `fresh_as_of(moment)` and
returns nothing when it is false, rather than returning a partial answer. The
honest responses to a stale graph are to rebuild it or to fall back; guessing
is not among them.
"""

from __future__ import annotations

from echo_graph.csr import (
    FORMAT_VERSION,
    HINT_CODES,
    HINT_NONE,
    MAGIC,
    SEGMENT_GLOB,
    GraphBuildError,
    GraphManifest,
    ScopeGraph,
    publish_graph,
)
from echo_segment.errors import SegmentError, StoreError

__all__ = [
    "FORMAT_VERSION",
    "HINT_CODES",
    "HINT_NONE",
    "MAGIC",
    "SEGMENT_GLOB",
    "GraphBuildError",
    "GraphManifest",
    "ScopeGraph",
    "SegmentError",
    "StoreError",
    "publish_graph",
]
