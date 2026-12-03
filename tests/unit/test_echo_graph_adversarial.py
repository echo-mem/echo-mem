"""Echo Graph, attacked.

An adversarial pass over the vector layer found eighteen defects, eight of
them silent wrong answers. The assumption here is that this layer has the
same density of them, so each test below is the smallest input that would
make a traversal answer confidently and wrongly.

Three of these failed against the first version of this module and are kept
as regressions rather than as documentation:

  * `orphans` reported a node id the scope does not hold as an orphan,
    because degree-is-zero and node-does-not-exist are the same number. The
    SQL selects FROM "Node", so it reports neither.
  * `expand(limit=-1)` silently dropped the last candidate, because
    `[:limit]` counts from the end.
  * a repeated seed was visited once per occurrence and kept the better rank,
    so duplicating a seed promoted its neighbours past another seed's.

The ordering below is by damage. A silent wrong answer is worse than a
crash, because a crash gets attributed and a reordered candidate list does
not.
"""

from __future__ import annotations

import numpy as np
import pytest

from echo_memory.index.errors import EchoIndexError, SegmentError
from echo_memory.index.graph import (
    HINT_CODES,
    HINT_NONE,
    GraphSegment,
    ScopeGraph,
    graph_sections,
    publish_graph,
)
from echo_memory.index.segment import T_OPEN, plan_sections
from echo_memory.index.vector import scope_dir

GROUP = "adversarial"

# Real graphids are around 1.1e15 - a label id in the high 16 bits and a
# sequence in the low 48 - so every id here is in that range rather than in
# the 1..100 range a test would otherwise reach for. Small ids hide exactly
# the class of bug that matters: an int64 that stops being exact somewhere
# between 2**53 and 2**63.
BASE_NODE = 1_125_899_906_842_624      # 2**50, a plausible Node label id
BASE_EDGE = 1_407_374_883_553_280      # 2**50 + 2**48, a plausible FACT one


def _publish(tmp_path, nodes, edges, *, group=GROUP, watermark=1_000_000):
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


def _graphid_graph(tmp_path):
    """Four nodes and three edges at realistic graphid magnitudes."""
    n = [BASE_NODE + i for i in range(4)]
    e = [
        (BASE_EDGE + 0, n[0], n[1], "led_to", 1, T_OPEN),
        (BASE_EDGE + 1, n[1], n[2], "caused_by", 2, T_OPEN),
        (BASE_EDGE + 2, n[2], n[3], None, 3, T_OPEN),
    ]
    _publish(tmp_path, n, e)
    return n, [x[0] for x in e]


# --- silent wrong answers ------------------------------------------------


def test_an_unknown_node_is_not_an_orphan(tmp_path):
    """FAILED against the first version. `erasure._orphans` selects FROM
    "Node" and filters by `id = ANY(candidates)`, so a candidate that is not
    a node in this scope produces no row at all. A degree-only test cannot
    tell "no edges" from "no such node" - both are zero - and reports the
    second as the first, putting a node that does not exist into an erasure
    plan an operator is about to approve."""
    n, _e = _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.orphans([n[0] + 9_999], erased=[]) == []
        assert g.orphans([n[0] + 9_999], erased=[BASE_EDGE + 0]) == []
        # ...while a node that IS here and loses its only edge still is one.
        assert g.orphans([n[0]], erased=[BASE_EDGE + 0]) == [n[0]]


def test_a_negative_limit_does_not_silently_drop_the_last_candidate(tmp_path):
    """FAILED against the first version, and against the SQL readers it
    replaces, which both end `[:limit]`. A negative limit counts from the far
    end: `limit=-1` returns everything but the last, which reads as a
    successful short list."""
    _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        with pytest.raises(EchoIndexError, match="limit=-1"):
            g.expand([BASE_EDGE], -1)
        with pytest.raises(EchoIndexError, match="limit=-1"):
            g.authored_candidates([BASE_EDGE], -1)
        assert g.expand([BASE_EDGE], 0) == []


def test_as_of_at_t_open_keeps_every_live_edge(tmp_path):
    """The defect Echo Index shipped, in this layer's spelling. `t_invalid >
    as_of` is NOT equivalent to `t_invalid IS NULL OR t_invalid > as_of` once
    NULL is T_OPEN: at as_of = T_OPEN it is false for exactly the open rows,
    so every live edge disappears. An empty chain reads as "nothing caused
    this", which is a sentence the system is specifically built not to say
    wrongly."""
    _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert int(g.live(as_of=int(T_OPEN)).sum()) == 3
        assert int(g.live(as_of=int(T_OPEN) - 1).sum()) == 3
        # n0 -led_to-> n1 and n1 -caused_by-> n2 both say something CAUSED
        # n1: the first from the source end, the second from the target end.
        # So downstream from n0 reaches n1 and stops, while upstream from n1
        # picks up both links - which is the orientation fold working, and
        # it has to keep working at this as_of rather than returning nothing.
        assert len(g.causal_chains(
            [BASE_NODE], upstream=False, max_hops=3, as_of=int(T_OPEN))) == 1
        assert len(g.causal_chains(
            [BASE_NODE + 1], upstream=True, max_hops=3, as_of=int(T_OPEN))) == 2
        assert int(g.degree(as_of=int(T_OPEN)).sum()) == 6


def test_an_id_above_two_to_the_fifty_three_cannot_arrive_as_a_float(tmp_path):
    """A float64 at or above 2**53 has already lost the bit that separates it
    from its neighbour before this function sees it, so the test is on
    magnitude rather than on round-tripping. Matching a neighbouring id here
    is not a ranking quirk, it is a walk that starts from somebody else's
    node."""
    _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        with pytest.raises(EchoIndexError, match=r"2\*\*53"):
            g.incident_edges(np.asarray([2.0**53 + 2]))
        # Below the boundary a float id is still exact and still accepted.
        assert g.incident_edges(np.asarray([1.0, 2.0])) == []


def test_a_lookup_for_an_id_between_two_real_ones_finds_neither(tmp_path):
    """`np.searchsorted` returns an insertion point, which is a valid local
    index belonging to a different node. Without confirming the hit, a seed
    id from a scope that was not built lands on whichever node sorts next and
    returns its neighbours."""
    n, e = _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        between = n[1] + 0  # exists
        assert g.local_node(between) == 1
        assert g.local_node(n[-1] + 1) is None      # past the end
        assert g.local_node(n[0] - 1) is None       # before the start
        assert g.incident_edges([n[-1] + 1]) == []
        assert g.local_edge(e[-1] + 1) is None
        assert g.local_edge(e[0] - 1) is None


def test_an_edge_between_two_frontier_nodes_is_not_counted_twice(tmp_path):
    """A CSR holds a slot for this edge under each endpoint. The SQL returns
    the row once. Anything that counts incident edges - a routing decision,
    an expansion budget - differs by one per such edge, and a dense
    neighbourhood is mostly such edges."""
    n, _e = _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        found = g.incident_edges([n[0], n[1]])
        assert len(found) == len(set(found)) == 2


def test_a_self_loop_appears_once_in_traversal_and_twice_in_degree(tmp_path):
    """Two different questions with two different right answers, and the
    temptation is to make them agree. Incidence is a row test, so a self-loop
    matches once; `scratchpad.py` counts `start_id UNION ALL end_id`, so it
    contributes two to centrality."""
    a = BASE_NODE
    _publish(tmp_path, [a, a + 1], [
        (BASE_EDGE, a, a, "led_to", 1, T_OPEN),
        (BASE_EDGE + 1, a, a + 1, None, 1, T_OPEN),
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.incident_edges([a]) == [BASE_EDGE, BASE_EDGE + 1]
        assert list(g.degree([a])) == [3]
        # A self-loop walked downstream reaches the node it started from, and
        # `expanded` stops it there rather than looping to max_hops.
        chains = g.causal_chains([a], upstream=False, max_hops=6)
        assert [[edge for edge, _ in c] for c in chains] == [[BASE_EDGE]]


def test_a_future_dated_fact_is_live_now_exactly_as_the_sql_says(tmp_path):
    """`live_clause(alias, None)` is `t_invalid IS NULL` and tests t_valid
    not at all, so a fact stamped in the future is returned by every "live"
    read. That is surprising enough to look like a bug and fixing it here
    would make this layer disagree with every shipped reader - which is the
    one thing a replacement may not do."""
    a = BASE_NODE
    _publish(tmp_path, [a, a + 1], [
        (BASE_EDGE, a, a + 1, "led_to", 2_000_000_000, T_OPEN),
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert list(g.live()) == [True]
        assert g.causal_step([a], upstream=False)
        assert list(g.live(as_of=1_000_000)) == [False]
        assert g.causal_step([a], upstream=False, as_of=1_000_000) == []


def test_an_edge_retracted_exactly_at_the_asked_moment_is_gone(tmp_path):
    """`t_invalid > as_of`, strictly. An edge retracted at T is not part of
    the world at T, and the off-by-one in the other direction keeps a
    superseded fact alive for one second - which is a second during which a
    retraction did not take effect."""
    a = BASE_NODE
    _publish(tmp_path, [a, a + 1], [(BASE_EDGE, a, a + 1, "led_to", 100, 200)])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert list(g.live(as_of=199)) == [True]
        assert list(g.live(as_of=200)) == [False]
        assert list(g.degree([a], as_of=200)) == [0]
        assert g.causal_step([a], upstream=False, as_of=200) == []


def test_degree_at_an_instant_and_traversal_at_an_instant_agree(tmp_path):
    """The audit asks for the bitemporal predicate at traversal time AND at
    degree time, which is an invitation to write it twice. One edge visible
    to one and not the other is a centrality that disagrees with the facts
    beneath it."""
    a = BASE_NODE
    _publish(tmp_path, [a, a + 1, a + 2], [
        (BASE_EDGE, a, a + 1, None, 10, 100),
        (BASE_EDGE + 1, a, a + 2, None, 50, T_OPEN),
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        for moment in (5, 10, 49, 50, 99, 100, 101):
            reachable = g.incident_edges([a], as_of=moment)
            assert int(g.degree([a], as_of=moment)[0]) == len(reachable), moment


def test_a_hint_outside_cause_is_source_puts_the_cause_at_the_target(tmp_path):
    """Four of the five hints are cause-at-target and only `led_to` is
    cause-at-source. Getting this backwards does not fail - it returns a
    chain, reversed, with every link real."""
    a = BASE_NODE
    for hint, downstream_from_a in (
        ("led_to", True),        # A led_to B: A is the cause
        ("caused_by", False),    # A caused_by B: B is the cause
        ("enabled_by", False),
        ("blocked_by", False),
    ):
        _publish(tmp_path, [a, a + 1],
                 [(BASE_EDGE, a, a + 1, hint, 1, T_OPEN)], group=f"g-{hint}")
        with ScopeGraph.open(tmp_path, f"g-{hint}") as g:
            down = g.causal_step([a], upstream=False)
            assert bool(down) is downstream_from_a, hint
            assert bool(g.causal_step([a], upstream=True)) is not downstream_from_a


def test_the_walk_reports_a_diamond_once_by_its_first_route(tmp_path):
    """Two routes to the same fact. `used` reports it once, by the route that
    arrived first, which is the shortest. Without it the same fact appears in
    two chains and `_maximal` keeps both."""
    a = BASE_NODE
    _publish(tmp_path, [a, a + 1, a + 2, a + 3], [
        (BASE_EDGE + 0, a, a + 1, "led_to", 1, T_OPEN),
        (BASE_EDGE + 1, a, a + 2, "led_to", 1, T_OPEN),
        (BASE_EDGE + 2, a + 1, a + 3, "led_to", 1, T_OPEN),
        (BASE_EDGE + 3, a + 2, a + 3, "led_to", 1, T_OPEN),
    ])
    with ScopeGraph.open(tmp_path, GROUP) as g:
        chains = g.causal_chains([a], upstream=False, max_hops=4)
        reached = [c[-1][0] for c in chains]
        assert len(reached) == len(set(reached)) == 4


def test_a_walk_from_an_unknown_seed_is_empty_not_everything(tmp_path):
    """An empty frontier must not degenerate into "match anything", which is
    what an unguarded `IN ()` or an empty `isin` can become."""
    _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.causal_step([999], upstream=False) == []
        assert g.causal_chains([999], upstream=False, max_hops=3) == []
        assert g.contradictions([999]) == []
        assert g.incident_edges([]) == []
        assert g.expand([], 10) == []


def test_exclusion_does_not_leak_into_a_later_call(tmp_path):
    """`degree(exclude=...)` masks a copy, not the mapped array. Writing
    through a memory-mapped view would make one erasure plan change every
    later read in the process."""
    n, e = _graphid_graph(tmp_path)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        before = list(g.degree())
        assert g.orphans([n[0]], erased=[e[0]]) == [n[0]]
        assert list(g.degree()) == before


# --- refusals, which are the cheap half ----------------------------------


def test_unsorted_node_ids_are_refused_at_write_time(tmp_path):
    """Binary search over an unsorted array does not fail. It returns the
    wrong node, for every lookup, forever."""
    with pytest.raises(SegmentError, match="strictly ascending"):
        publish_graph(
            tmp_path, GROUP,
            node_ids=np.asarray([20, 10], dtype=np.int64),
            edge_ids=np.asarray([1], dtype=np.int64),
            src=np.asarray([0], dtype=np.int32),
            dst=np.asarray([1], dtype=np.int32),
            t_valid=np.asarray([1], dtype=np.int64),
            t_invalid=np.asarray([T_OPEN], dtype=np.int64),
            hint=np.asarray([0], dtype=np.int8),
            conf=np.asarray([0.9], dtype=np.float32),
        )


def test_duplicate_edge_ids_are_refused(tmp_path):
    with pytest.raises(SegmentError, match="strictly ascending"):
        publish_graph(
            tmp_path, GROUP,
            node_ids=np.asarray([10, 20], dtype=np.int64),
            edge_ids=np.asarray([7, 7], dtype=np.int64),
            src=np.asarray([0, 0], dtype=np.int32),
            dst=np.asarray([1, 1], dtype=np.int32),
            t_valid=np.asarray([1, 1], dtype=np.int64),
            t_invalid=np.asarray([T_OPEN, T_OPEN], dtype=np.int64),
            hint=np.asarray([0, 0], dtype=np.int8),
            conf=np.asarray([0.9, 0.9], dtype=np.float32),
        )


def test_an_endpoint_outside_the_node_array_is_refused(tmp_path):
    """Fancy indexing with an out-of-range local index raises, but a NEGATIVE
    one wraps silently to the end of the array and returns a real node."""
    with pytest.raises(SegmentError, match="local index outside"):
        publish_graph(
            tmp_path, GROUP,
            node_ids=np.asarray([10, 20], dtype=np.int64),
            edge_ids=np.asarray([7], dtype=np.int64),
            src=np.asarray([-1], dtype=np.int32),
            dst=np.asarray([1], dtype=np.int32),
            t_valid=np.asarray([1], dtype=np.int64),
            t_invalid=np.asarray([T_OPEN], dtype=np.int64),
            hint=np.asarray([0], dtype=np.int8),
            conf=np.asarray([0.9], dtype=np.float32),
        )


def test_a_payload_array_of_the_wrong_length_is_refused(tmp_path):
    with pytest.raises(SegmentError, match="shape"):
        publish_graph(
            tmp_path, GROUP,
            node_ids=np.asarray([10, 20], dtype=np.int64),
            edge_ids=np.asarray([7], dtype=np.int64),
            src=np.asarray([0], dtype=np.int32),
            dst=np.asarray([1], dtype=np.int32),
            t_valid=np.asarray([1, 2], dtype=np.int64),   # one too many
            t_invalid=np.asarray([T_OPEN], dtype=np.int64),
            hint=np.asarray([0], dtype=np.int8),
            conf=np.asarray([0.9], dtype=np.float32),
        )


def test_a_tampered_indptr_is_refused_at_open(tmp_path):
    """The structural checks run again on open, not only on write, because
    the file is what a later process reads and nothing guarantees it was this
    process that wrote it. An indptr whose last entry is short does not
    raise - it silently hides the tail of the incidence list."""
    _graphid_graph(tmp_path)
    path = scope_dir(tmp_path, GROUP) / "graph-000001.egr"
    offsets, _total = plan_sections(graph_sections(4, 3))
    raw = bytearray(path.read_bytes())
    at = offsets["indptr"] + 4 * 8      # the last of five entries
    raw[at : at + 8] = (4).to_bytes(8, "little")
    path.write_bytes(bytes(raw))
    with pytest.raises(SegmentError, match="indptr runs"):
        GraphSegment(path)


def test_a_graph_segment_is_not_an_index_segment(tmp_path):
    """Both live in the same scope directory. Opening one as the other would
    read a vector block as an indptr."""
    from echo_memory.index.segment import Segment

    _graphid_graph(tmp_path)
    path = scope_dir(tmp_path, GROUP) / "graph-000001.egr"
    with pytest.raises(SegmentError, match="not an Echo segment"):
        Segment(path)


def test_freshness_is_a_closed_interval_at_the_watermark(tmp_path):
    """`as_of <= watermark` is exact and anything later is not. The boundary
    matters because a traversal cannot be patched: unlike a ranking, an edge
    added after the build creates a path rather than reorders one."""
    _publish(tmp_path, [BASE_NODE, BASE_NODE + 1],
             [(BASE_EDGE, BASE_NODE, BASE_NODE + 1, None, 1, T_OPEN)],
             watermark=500)
    with ScopeGraph.open(tmp_path, GROUP) as g:
        assert g.fresh_as_of(499)
        assert g.fresh_as_of(500)
        assert not g.fresh_as_of(501)
