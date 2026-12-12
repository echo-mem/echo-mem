"""Personalised PageRank ranking, without a database.

The integration suite (`test_ppr_channel`) proves the channel reaches the
walk and labels its facts. What it cannot prove cheaply is the ranking
itself: that proximity to a seed decays with distance, that a component the
seeds cannot reach scores zero rather than merely low, and that two runs
score the same thing twice. Those are properties of the pure functions, so
they are pinned here where they run on every machine, not only where a
Postgres happens to be reachable.
"""

from __future__ import annotations

import itertools

import pytest

from echo_memory.retrieval import ppr


def _line_edges(*nodes):
    return list(itertools.pairwise(nodes))


def _scores(edges, seeds, **kwargs):
    return ppr.personalised_pagerank(ppr.adjacency_from_edges(edges), seeds, **kwargs)


# --- the ranking -----------------------------------------------------------


def test_scores_sum_to_one():
    scores = _scores(_line_edges("a", "b", "c", "d"), ["a"])
    assert scores.keys() == {"a", "b", "c", "d"}
    assert sum(scores.values()) == pytest.approx(1.0)


def test_distance_decays_from_the_seed():
    """b > c > d > e, and the seed sits between b and c rather than on top:
    a leaf seed passes all of its flow to its sole neighbour, so that
    neighbour can outscore the seed itself. (Cross-checked against
    networkx's pagerank on this graph: a=0.2901, b=0.3295, c=0.1953.)
    The seed-incident edge still leads, because it sums both endpoints."""
    scores = _scores(_line_edges("a", "b", "c", "d", "e"), ["a"])
    assert scores["b"] > scores["a"] > scores["c"] > scores["d"] > scores["e"]


def test_a_disconnected_component_scores_zero_not_merely_low():
    """Zero is the claim the candidate pull relies on: an edge in a component
    the seeds cannot reach must not be ranked at the bottom of the list, it
    must not be in the list. A merely small score would still be appended
    by a caller truncating at LIST_DEPTH on a small graph."""
    edges = _line_edges("a", "b", "c") + _line_edges("x", "y")
    scores = _scores(edges, ["a"])
    assert scores["x"] == 0.0
    assert scores["y"] == 0.0


def test_two_seeds_share_the_teleport_set():
    scores = _scores(_line_edges("a", "b", "c", "d"), ["a", "d"])
    assert scores["a"] == pytest.approx(scores["d"])
    assert scores["b"] == pytest.approx(scores["c"])
    # The middle pair outscores both leaf seeds, for the leaf reason above.
    assert scores["b"] > scores["a"]


def test_an_isolated_seed_keeps_all_the_mass():
    """A named entity with no live fact is dangling: its mass redistributes
    to the teleport set, which is itself, rather than leaking out of a
    normalised vector."""
    scores = _scores(_line_edges("a", "b"), ["lonely"])
    assert scores["lonely"] == pytest.approx(1.0)
    assert scores["a"] == 0.0


def test_no_seeds_scores_nothing():
    assert _scores(_line_edges("a", "b"), []) == {}


def test_the_ranking_is_fixed_rather_than_arbitrary():
    edges = _line_edges("a", "b", "c", "d")
    assert _scores(edges, ["a"]) == _scores(list(reversed(edges)), ["a"])


def test_self_loops_are_not_transitions():
    adjacency = ppr.adjacency_from_edges([("a", "a"), ("a", "b")])
    assert adjacency == {"a": ["b"], "b": ["a"]}


def test_parallel_facts_count_with_multiplicity():
    """Two live facts between the same pair are two transitions. Collapsing
    them would say the walk crosses that pair no more easily than a pair
    joined by one fact, which is not the graph the store holds."""
    adjacency = ppr.adjacency_from_edges([("a", "b"), ("a", "b"), ("b", "c")])
    assert adjacency["a"] == ["b", "b"]
    scores = ppr.personalised_pagerank(adjacency, ["a"])
    assert scores["b"] > scores["c"]


def test_an_alpha_nothing_has_measured_is_refused():
    """alpha=0 never leaves the seeds and alpha=1 never restarts to them.
    Either is a setting that is right while the ranking it names is not
    PPR, which this codebase refuses elsewhere (see paths.MAX_DEPTH)."""
    adjacency = ppr.adjacency_from_edges(_line_edges("a", "b"))
    for bad in (0.0, 1.0, -0.5, 1.5):
        with pytest.raises(ValueError, match="alpha"):
            ppr.personalised_pagerank(adjacency, ["a"], alpha=bad)


# --- edges from node scores ------------------------------------------------


def test_an_edge_joining_two_near_nodes_outranks_a_far_one():
    scores = {"a": 0.4, "b": 0.3, "c": 0.1, "d": 0.01}
    edges = [("3", "c", "d"), ("1", "a", "b"), ("2", "b", "c")]
    assert ppr.rank_edges(edges, scores, limit=10) == ["1", "2", "3"]


def test_a_zero_score_edge_is_not_ranked_at_all():
    scores = {"a": 0.9, "b": 0.1}
    edges = [("1", "x", "y"), ("2", "a", "b")]
    assert ppr.rank_edges(edges, scores, limit=10) == ["2"]


def test_self_loop_facts_are_not_candidates():
    assert ppr.rank_edges([("1", "a", "a")], {"a": 1.0}, limit=10) == []


def test_ties_break_on_edge_id_as_a_number_not_a_string():
    """Edge id is arbitrary as relevance and fixed as order. As a string,
    "10" sorts before "2"; as the number it is, it does not, and a rerun of
    the eval has to score the same thing twice."""
    scores = {"a": 0.5, "b": 0.5}
    edges = [("10", "a", "b"), ("2", "a", "b")]
    assert ppr.rank_edges(edges, scores, limit=10) == ["2", "10"]


def test_the_limit_truncates():
    scores = {"a": 0.4, "b": 0.3, "c": 0.2}
    edges = [("1", "a", "b"), ("2", "b", "c"), ("3", "a", "c")]
    assert ppr.rank_edges(edges, scores, limit=2) == ["1", "3"]


# --- candidates() over a fake connection -----------------------------------
#
# The node lookup and the bulk edge pull are the only two statements
# candidates() issues, and both are answered here by table content rather
# than by a database. What this proves is the routing (no seed, no pull),
# the scope and liveness predicates reaching the pull, and the oversized
# graph declining. The SQL itself is proven by the integration suite.


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self, nodes, edges):
        self.nodes = nodes
        self.edges = edges
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append(sql)
        if "graph_node" in sql:
            return _Rows(list(self.nodes))
        if "graph_edge" in sql:
            return _Rows(list(self.edges))
        raise AssertionError(f"unexpected statement: {sql}")


NODES = [("1", "alpha"), ("2", "the pool"), ("3", "omega"), ("4", "gamma")]
EDGES = [
    ("10", "1", "2"),
    ("11", "2", "3"),
    ("12", "4", "4"),  # self-loop: never a transition, never a candidate
    ("13", "3", "4"),
]


def test_a_single_named_entity_fires_where_the_path_channel_declines():
    """The shape this channel exists for. `paths.candidates` returns []
    for one named entity by construction; PPR teleports to it."""
    conn = FakeConn(NODES, EDGES)
    got = ppr.candidates(conn, "g1", "alpha", limit=10)
    assert got[0] == "10", "the seed's own fact should lead its neighbourhood"
    assert "11" in got
    assert "12" not in got


def test_a_query_naming_nothing_declines_before_pulling_edges():
    conn = FakeConn(NODES, EDGES)
    assert ppr.candidates(conn, "g1", "something entirely else", limit=10) == []
    edge_pulls = [s for s in conn.statements if "graph_edge" in s]
    assert edge_pulls == [], "a seedless query still pulled the whole scope graph"


def test_the_pull_is_scoped_and_live():
    conn = FakeConn(NODES, EDGES)
    ppr.candidates(conn, "g1", "alpha", limit=10)
    pull = next(s for s in conn.statements if "graph_edge" in s)
    assert "e.group_id = %s" in pull
    assert "t_invalid IS NULL" in pull


def test_a_graph_past_the_cap_declines_rather_than_truncating(monkeypatch):
    """MAX_GRAPH_EDGES+1 rows come back from the LIMIT, and candidates()
    refuses the lot instead of ranking the prefix it happened to pull."""
    monkeypatch.setattr(ppr, "MAX_GRAPH_EDGES", 2)
    conn = FakeConn(NODES, EDGES)
    assert ppr.candidates(conn, "g1", "alpha", limit=10) == []


def test_an_unmeasured_alpha_is_refused_before_any_query():
    conn = FakeConn(NODES, EDGES)
    with pytest.raises(ValueError, match="alpha"):
        ppr.candidates(conn, "g1", "alpha", limit=10, alpha=1.0)
    assert conn.statements == []
