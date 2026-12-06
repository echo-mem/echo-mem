"""Echo Graph, structurally.

These are the properties the CSR claims about itself: that an edge is
reachable from either endpoint, that it is reachable exactly once, that
degree counts what `scratchpad.py` counts, that the bitemporal predicate has
the two clauses the SQL has, and that the causal hop re-orients by the hint
the way `causality._causal_step` does.

The traversal methods are checked here against hand-worked expectations on a
small graph; they are checked against the AGE readers they replace in
tests/integration/test_echo_graph_parity.py. Both matter and neither
substitutes for the other: this file says the structure means what it says,
the parity file says the structure answers what the engine asks.
"""

from __future__ import annotations

import numpy as np
import pytest

from echo_memory.index.graph import (
    CAUSE_IS_SOURCE_CODES,
    HINT_CODES,
    HINT_NAMES,
    HINT_NONE,
    GraphManifest,
    GraphSegment,
    ScopeGraph,
    build_csr,
    collect_graphs,
    publish_graph,
)
from echo_memory.index.segment import T_OPEN
from echo_memory.index.vector import scope_dir

GROUP = "a-scope"


def _publish(tmp_path, nodes, edges, *, group=GROUP, watermark=1_000_000):
    """Publish a graph described by node ids and `(edge_id, u, v, hint, tv, ti)`.

    `u` and `v` are EXTERNAL node ids; the local resolution happens here so a
    test reads as the graph it means rather than as index arithmetic.
    """
    node_ids = np.asarray(sorted(nodes), dtype=np.int64)
    local = {int(n): i for i, n in enumerate(node_ids)}
    edges = sorted(edges, key=lambda e: e[0])
    return publish_graph(
        tmp_path,
        group,
        node_ids=node_ids,
        edge_ids=np.asarray([e[0] for e in edges], dtype=np.int64),
        src=np.asarray([local[e[1]] for e in edges], dtype=np.int32),
        dst=np.asarray([local[e[2]] for e in edges], dtype=np.int32),
        t_valid=np.asarray([e[4] for e in edges], dtype=np.int64),
        t_invalid=np.asarray([e[5] for e in edges], dtype=np.int64),
        hint=np.asarray([HINT_CODES.get(e[3], HINT_NONE) for e in edges], dtype=np.int8),
        conf=np.full(len(edges), 0.9, dtype=np.float32),
        watermark=watermark,
    )


# A chain with a branch and a contradiction, used by most of what follows:
#
#   10 --100 led_to--> 20 --101 caused_by-- 30        (30 causes 20)
#   20 --102 enabled_by--> 40
#   10 --103 contradicts-- 40
#   30 --104 (no hint)--> 40
_NODES = [10, 20, 30, 40]
_EDGES = [
    (100, 10, 20, "led_to", 1, T_OPEN),
    (101, 20, 30, "caused_by", 2, T_OPEN),
    (102, 20, 40, "led_to", 3, T_OPEN),
    (103, 10, 40, "contradicts", 4, T_OPEN),
    (104, 30, 40, None, 5, T_OPEN),
]


def _chain(tmp_path):
    _publish(tmp_path, _NODES, _EDGES)
    return ScopeGraph.open(tmp_path, GROUP)


# --- the format ----------------------------------------------------------


def test_a_published_graph_opens_with_what_it_published(tmp_path):
    manifest = _publish(tmp_path, _NODES, _EDGES)
    assert manifest.generation == 1
    assert (manifest.n_nodes, manifest.n_edges) == (4, 5)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert list(g.node_ids) == _NODES
        assert list(g.edge_ids) == [e[0] for e in _EDGES]
        assert g.watermark == 1_000_000


def test_a_scope_with_no_graph_is_none_not_an_error(tmp_path):
    """The normal state between a scope's first write and its first build.
    The caller's correct response is the SQL path, so this must not raise."""
    assert ScopeGraph.open(tmp_path, "never-built") is None


def test_publishing_again_makes_a_new_generation_and_keeps_the_old_file(tmp_path):
    _publish(tmp_path, _NODES, _EDGES)
    second = _publish(tmp_path, _NODES, _EDGES[:2])
    assert second.generation == 2
    d = scope_dir(tmp_path, GROUP)
    assert {p.name for p in d.glob("graph-*.egr")} == {
        "graph-000001.egr",
        "graph-000002.egr",
    }
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.n_edges == 2
    assert collect_graphs(tmp_path, GROUP, keep=0) == ["graph-000001.egr"]


def test_an_empty_scope_is_a_legal_graph(tmp_path):
    """Unlike a vector segment, which needs a dimension it cannot guess, an
    empty graph is completely described: no nodes, no edges, indptr [0]."""
    _publish(tmp_path, [], [])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert (g.n_nodes, g.n_edges) == (0, 0)
        assert g.incident_edges([1]) == []
        assert g.causal_step([1], upstream=False) == []
        assert g.expand([1], 5) == []
        assert list(g.degree()) == []


def test_build_csr_orders_each_nodes_slots_by_edge_id(tmp_path):
    """The slots arrive as every start then every end, so a stable sort keyed
    on the node alone would order starts-before-ends within a node - which is
    not edge id order and not any order a reader could name."""
    node_ids = np.asarray([10, 20], dtype=np.int64)
    # Edge 0 has node 1 as its END, edge 1 has it as its START.
    src = np.asarray([0, 1], dtype=np.int32)
    dst = np.asarray([1, 0], dtype=np.int32)
    indptr, _indices, inc_edge = build_csr(node_ids, src, dst)
    assert list(indptr) == [0, 2, 4]
    assert list(inc_edge[indptr[1] : indptr[2]]) == [0, 1]


# --- undirected incidence ------------------------------------------------


def test_an_edge_is_reachable_from_either_endpoint(tmp_path):
    with _chain(tmp_path) as g:
        assert 100 in g.incident_edges([10])
        assert 100 in g.incident_edges([20])


def test_an_edge_whose_both_ends_are_in_the_frontier_is_returned_once(tmp_path):
    """`start_id = ANY(...) OR end_id = ANY(...)` returns such a row once. A
    CSR walks two slots for it, so without the dedupe the edge arrives twice
    and anything counting results double-counts it."""
    with _chain(tmp_path) as g:
        assert g.incident_edges([10, 20]) == [100, 101, 102, 103]


def test_a_self_loop_is_one_edge_in_traversal_and_two_in_degree(tmp_path):
    """The two differ in the SQL and so they differ here. Incidence is a row
    test, so a self-loop matches once; `scratchpad.py`'s degree is a count
    over `start_id UNION ALL end_id`, so it contributes two."""
    _publish(tmp_path, [10, 20], [(100, 10, 10, None, 1, T_OPEN),
                                  (101, 10, 20, None, 1, T_OPEN)])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.incident_edges([10]) == [100, 101]
        assert list(g.degree([10, 20])) == [3, 1]


def test_neighbours_are_the_nodes_one_undirected_hop_away(tmp_path):
    with _chain(tmp_path) as g:
        assert g.neighbours([20]) == [10, 30, 40]


# --- identity ------------------------------------------------------------


def test_an_id_this_scope_does_not_hold_resolves_to_nothing(tmp_path):
    """searchsorted returns an INSERTION POINT, not a match. 25 would land
    between 20 and 30, and taking that position without comparing hands back
    node 30's neighbours for a node that is not here."""
    with _chain(tmp_path) as g:
        assert g.local_node(25) is None
        assert g.local_node(5) is None
        assert g.local_node(45) is None
        assert g.local_node(20) == 1
        assert g.incident_edges([25]) == []


def test_ids_may_arrive_as_decimal_strings(tmp_path):
    """Every existing reader carries fact ids as strings, because that is
    what `id::text` produces and what crosses the MCP boundary."""
    with _chain(tmp_path) as g:
        assert g.incident_edges(["10"]) == g.incident_edges([10])
        assert g.expand(["100"], 5) == g.expand([100], 5)


# --- bitemporal validity -------------------------------------------------


def test_live_now_matches_the_sql_which_only_tests_t_invalid(tmp_path):
    """`live_clause(alias, None)` is `t_invalid IS NULL` and nothing else, so
    a fact whose t_valid is in the future is still "live now". That is
    surprising and it is the shipped behaviour; matching it is the job."""
    _publish(tmp_path, [10, 20], [(100, 10, 20, None, 2_000_000_000, T_OPEN)])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert list(g.live()) == [True]
        assert list(g.live(as_of=1)) == [False]


def test_as_of_t_open_does_not_hide_every_live_edge(tmp_path):
    """The regression. `t_invalid > as_of` alone is false for exactly the
    rows that are open when as_of is T_OPEN, so every live edge vanishes and
    the caller gets an empty answer rather than an error. The SQL has two
    clauses - IS NULL, OR greater - and so must this."""
    with _chain(tmp_path) as g:
        assert int(g.live(as_of=int(T_OPEN)).sum()) == 5
        assert int(g.live(as_of=int(T_OPEN) - 1).sum()) == 5
        assert g.causal_step([10], upstream=False, as_of=int(T_OPEN))


def test_the_as_of_boundaries_are_the_sql_boundaries(tmp_path):
    """`t_valid <= T AND (t_invalid IS NULL OR t_invalid > T)`: valid at its
    own t_valid, dead at its own t_invalid."""
    _publish(tmp_path, [10, 20], [(100, 10, 20, None, 100, 200)])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert list(g.live(as_of=99)) == [False]
        assert list(g.live(as_of=100)) == [True]
        assert list(g.live(as_of=199)) == [True]
        assert list(g.live(as_of=200)) == [False]


def test_temporal_false_with_an_as_of_is_refused(tmp_path):
    """One asks for every version and the other for the versions valid at an
    instant. Silently preferring one is how an erasure plan starts applying a
    live filter the SQL does not have."""
    with _chain(tmp_path) as g, pytest.raises(Exception, match="contradiction"):
        g.live(as_of=5, temporal=False)


# --- degree and orphans --------------------------------------------------


def test_degree_counts_only_the_live_subset(tmp_path):
    _publish(tmp_path, [10, 20, 30], [
        (100, 10, 20, None, 1, T_OPEN),
        (101, 10, 30, None, 1, 50),        # retracted
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert list(g.degree([10, 20, 30])) == [1, 1, 0]
        assert list(g.degree([10, 20, 30], as_of=40)) == [2, 1, 1]
        assert list(g.degree([10, 20, 30], temporal=False)) == [2, 1, 1]


def test_degree_of_an_unknown_node_is_zero_not_somebody_elses(tmp_path):
    with _chain(tmp_path) as g:
        assert list(g.degree([25, 10])) == [0, 2]


def test_orphans_ignore_liveness_because_erasure_does(tmp_path):
    """A superseded edge is still a row. Treating a node as unreferenced
    because its only edge was retracted deletes an entity that history still
    points at - and `erasure._orphans` has no live filter for exactly that
    reason."""
    _publish(tmp_path, [10, 20, 30], [
        (100, 10, 20, None, 1, T_OPEN),
        (101, 10, 30, None, 1, 50),        # retracted, still pins node 30
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.orphans([20, 30], erased=[100]) == [20]
        assert g.orphans([20, 30], erased=[100, 101]) == [20, 30]
        assert g.orphans([20, 30], erased=[]) == []


# --- the orientation-aware causal hop ------------------------------------


def test_led_to_and_caused_by_traverse_identically(tmp_path):
    """(A)-[led_to]->(B) and (B)-[caused_by]->(A) are one claim written from
    opposite ends. A walk that trusted the arrow would follow one and miss
    the other."""
    _publish(tmp_path, [10, 20], [(100, 10, 20, "led_to", 1, T_OPEN)])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.causal_step([10], upstream=False) == [(100, 10, 20, "led_to")]
        assert g.causal_step([20], upstream=True) == [(100, 20, 10, "led_to")]

    _publish(tmp_path, [10, 20], [(100, 20, 10, "caused_by", 1, T_OPEN)],
             group="mirrored")
    with ScopeGraph.open(tmp_path, "mirrored") as g:
        # Written (B)-[caused_by]->(A): the cause is the TARGET, so walking
        # downstream from A reaches B exactly as led_to did.
        assert g.causal_step([10], upstream=False) == [(100, 10, 20, "caused_by")]
        assert g.causal_step([20], upstream=True) == [(100, 20, 10, "caused_by")]


def test_only_led_to_puts_the_cause_at_the_source(tmp_path):
    """CAUSE_IS_SOURCE is {led_to} and everything else is cause-at-target.
    Pinned as a code set because the file stores codes."""
    assert CAUSE_IS_SOURCE_CODES == frozenset({HINT_CODES["led_to"]})
    assert HINT_NAMES[HINT_CODES["enabled_by"]] == "enabled_by"


def test_a_hintless_edge_is_not_part_of_a_chain(tmp_path):
    with _chain(tmp_path) as g:
        # 104 joins 30 and 40 with no hint at all.
        assert all(edge != 104 for edge, *_ in g.causal_step([30], upstream=False))
        assert all(edge != 104 for edge, *_ in g.causal_step([40], upstream=True))


def test_contradicts_is_excluded_from_the_walk_and_reported_separately(tmp_path):
    """Symmetric, so walking it would grow a chain in a direction causality
    does not run - which is why `_causal_step` excludes it and
    `_contradictions` returns it."""
    with _chain(tmp_path) as g:
        assert all(edge != 103 for edge, *_ in g.causal_step([10], upstream=False))
        assert g.contradictions([10]) == [103]
        assert g.contradictions([40]) == [103]
        assert g.contradictions([30]) == []


def test_a_causal_step_is_ordered_by_edge_id(tmp_path):
    with _chain(tmp_path) as g:
        found = g.causal_step([20], upstream=False)
        assert [e for e, *_ in found] == sorted(e for e, *_ in found)


def test_a_walk_reconstructs_the_chain_that_reached_each_edge(tmp_path):
    with _chain(tmp_path) as g:
        chains = g.causal_chains([10], upstream=False, max_hops=3)
        assert [[e for e, _ in c] for c in chains] == [[100], [100, 102]]


def test_a_cycle_stops_at_the_node_already_expanded(tmp_path):
    """A causes B causes A is a thing a store can contain. Without the
    `expanded` set the walk runs to max_hops reporting the same pair."""
    _publish(tmp_path, [10, 20], [
        (100, 10, 20, "led_to", 1, T_OPEN),
        (101, 20, 10, "led_to", 2, T_OPEN),
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        chains = g.causal_chains([10], upstream=False, max_hops=6)
        assert [[e for e, _ in c] for c in chains] == [[100], [100, 101]]


def test_max_hops_bounds_the_walk(tmp_path):
    _publish(tmp_path, [1, 2, 3, 4], [
        (100, 1, 2, "led_to", 1, T_OPEN),
        (101, 2, 3, "led_to", 2, T_OPEN),
        (102, 3, 4, "led_to", 3, T_OPEN),
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert len(g.causal_chains([1], upstream=False, max_hops=1)) == 1
        assert len(g.causal_chains([1], upstream=False, max_hops=2)) == 2
        assert len(g.causal_chains([1], upstream=False, max_hops=3)) == 3


def test_a_retracted_link_is_not_walked(tmp_path):
    _publish(tmp_path, [1, 2, 3], [
        (100, 1, 2, "led_to", 1, T_OPEN),
        (101, 2, 3, "led_to", 2, 50),
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert [[e for e, _ in c] for c in g.causal_chains(
            [1], upstream=False, max_hops=3)] == [[100]]
        assert [[e for e, _ in c] for c in g.causal_chains(
            [1], upstream=False, max_hops=3, as_of=40)] == [[100], [100, 101]]


# --- expansion -----------------------------------------------------------


# Two disjoint pairs, so each seed has a neighbour nothing else reaches and
# the seed ranking is observable rather than coincidental.
_SPLIT_NODES = [1, 2, 3, 4, 5, 6]
_SPLIT_EDGES = [
    (200, 1, 2, None, 1, T_OPEN),      # seed A
    (201, 3, 4, None, 1, T_OPEN),      # seed B
    (202, 2, 5, None, 1, T_OPEN),      # only reachable from A
    (203, 4, 6, None, 1, T_OPEN),      # only reachable from B
]


def test_expand_excludes_the_seeds_and_ranks_by_seed(tmp_path):
    with _chain(tmp_path) as g:
        # Seed 100 touches 10 and 20: neighbours are 101, 102, 103.
        assert g.expand([100], 10) == [101, 102, 103]

    _publish(tmp_path, _SPLIT_NODES, _SPLIT_EDGES, group="split")
    with ScopeGraph.open(tmp_path, "split") as g:
        # A neighbour of the best-ranked seed outranks a neighbour of the
        # next, which is the whole ordering `_graph_candidates` promises.
        assert g.expand([200, 201], 10) == [202, 203]
        assert g.expand([201, 200], 10) == [203, 202]


def test_expand_respects_limit_after_ranking(tmp_path):
    with _chain(tmp_path) as g:
        assert g.expand([100], 2) == [101, 102]


def test_authored_expansion_is_two_tiers(tmp_path):
    """Tier 1 is the authored link itself, tier 2 is what it points at, and
    best tier wins - so a fact reached both ways ranks by the stronger
    reason."""
    with _chain(tmp_path) as g:
        got = g.authored_candidates([100], 10)
        # Links at 10 and 20: 100 (the seed, excluded), 101, 102, 103.
        assert got[:3] == [101, 102, 103]
        # 104 has no hint, so it can only arrive as a tier-2 far fact.
        assert got[-1] == 104


def test_authored_expansion_includes_contradicts(tmp_path):
    """Unlike the causal walk. A fact that contradicts what matched is among
    the most useful things an answer can carry; it is excluded from a chain
    only because a contradiction is not a step in one."""
    with _chain(tmp_path) as g:
        assert 103 in g.authored_candidates([100], 10)


def test_a_repeated_seed_takes_its_last_position_as_its_rank(tmp_path):
    """`{edge: i for i, edge in enumerate(seeds)}` gives a repeated seed its
    LAST index, and the SQL's `seeds` CTE is set membership so it is visited
    once. Walking the input list instead would visit it twice and keep the
    better rank, promoting a duplicated seed's neighbours."""
    _publish(tmp_path, _SPLIT_NODES, _SPLIT_EDGES, group="split")
    with ScopeGraph.open(tmp_path, "split") as g:
        # {200: 2, 201: 1}, so B outranks A despite A appearing first.
        assert g.expand([200, 201, 200], 10) == [203, 202]
        assert g.expand([200, 201], 10) == [202, 203]


# --- refusals ------------------------------------------------------------


def test_a_segment_from_another_format_is_refused(tmp_path):
    _publish(tmp_path, _NODES, _EDGES)
    path = scope_dir(tmp_path, GROUP) / "graph-000001.egr"
    raw = bytearray(path.read_bytes())
    raw[0:6] = b"ECHOIX"
    path.write_bytes(bytes(raw))
    with pytest.raises(Exception, match="not an Echo Graph segment"):
        GraphSegment(path)


def test_trailing_bytes_are_refused_rather_than_ignored(tmp_path):
    _publish(tmp_path, _NODES, _EDGES)
    path = scope_dir(tmp_path, GROUP) / "graph-000001.egr"
    with open(path, "ab") as fh:
        fh.write(b"\0" * 64)
    with pytest.raises(Exception, match="trailing bytes"):
        GraphSegment(path)


def test_a_manifest_that_disagrees_with_its_segment_is_refused(tmp_path):
    manifest = _publish(tmp_path, _NODES, _EDGES)
    d = scope_dir(tmp_path, GROUP)
    lying = GraphManifest(
        group_id=GROUP, generation=manifest.generation, segment=manifest.segment,
        n_nodes=4, n_edges=99, watermark=1,
    )
    (d / "graph.json").write_text(lying.to_json())
    with pytest.raises(Exception, match="graph manifest says"):
        ScopeGraph.open(tmp_path, GROUP)


def test_a_manifest_naming_a_missing_segment_is_refused(tmp_path):
    _publish(tmp_path, _NODES, _EDGES)
    (scope_dir(tmp_path, GROUP) / "graph-000001.egr").unlink()
    with pytest.raises(Exception, match="missing"):
        ScopeGraph.open(tmp_path, GROUP)


# --- the vocabulary guard ------------------------------------------------


def test_the_hint_vocabulary_matches_the_write_path():
    """The codes on disk are this package's, and the vocabulary is
    `write_episode`'s. They are not linked by an import - that would invert
    the dependency, since this sits under the storage layer - so they are
    linked by this.

    A hint added upstream must arrive here as a new code and, if it is
    cause-at-source, in CAUSE_IS_SOURCE_CODES. Failing here is the point:
    without it a new hint would build fine and orient as cause-at-target,
    which is a silently backwards chain rather than an error.
    """
    from echo_memory.ingestion.write_episode import (
        CAUSE_IS_SOURCE,
        VALID_CAUSAL_HINTS,
    )

    assert set(HINT_CODES) == VALID_CAUSAL_HINTS
    assert {HINT_NAMES[c] for c in CAUSE_IS_SOURCE_CODES} == CAUSE_IS_SOURCE
    assert HINT_NONE not in HINT_CODES.values(), (
        "0 is reserved for SQL NULL, so `has a hint` is `!= 0`"
    )
