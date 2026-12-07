"""Echo Graph must answer exactly what the AGE-backed readers answer.

This is the file that licenses the replacement. The format, the atomic swap,
the watermark and the structural checks are machinery; the only claim a
reader of this project should have to take on faith is that a traversal
through a memory-mapped CSR returns what the shipped reader returns, and
that claim is checked here against the readers themselves rather than
against a second implementation of their SQL.

Every arm runs the REAL function - `causality._causal_step`, `_walk`,
`_contradictions`, `authored.candidates`, `query_memory._graph_candidates`,
`erasure._orphans`, `scratchpad.scratchpad` - against the same seeded store
the CSR was built from. A parity test that re-implements the thing under
test agrees with itself.

Nothing here migrates a call site. The readers above are untouched; this
only proves the structure can serve them, which is the precondition for
moving them one at a time later.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from hash_embedder import HashEmbedder

from echo_graph.csr import ScopeGraph
from echo_index.format import T_OPEN
from echo_memory import erasure
from echo_memory.index.graph_build import build_graph_scope, delta, graph_scopes
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval import authored, causality, scratchpad
from echo_memory.retrieval.query_memory import _graph_candidates

REPO_ROOT = Path(__file__).parent.parent.parent
GROUP = "graph-parity"
OTHER = "graph-parity-other"


def _alembic(url: str, *argv: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", *argv],
        cwd=REPO_ROOT,
        env={**os.environ, "ECHO_MEMORY_DATABASE_URL": url},
        check=True,
    )


def _rebackfill(url: str) -> None:
    """Re-run migration 0039 over data that now exists.

    `migrated_db` takes the database to head before anything is written, so
    0039's backfill runs over an empty graph. Stepping back to 0038 and
    forward again runs the same SQL over the seeded store - which is the
    transformation a real deployment performs, and the one
    test_relational_graph_backfill.py proves is faithful.
    """
    _alembic(url, "downgrade", "0038")
    # Forward to HEAD, not to 0039. Stopping at 0039 replays the backfill but
    # leaves the database a schema that no deployment ever runs: without 0041
    # the relational graph is missing seven of AGE's indexes, and without 0042
    # `group_state.graph_epoch` does not exist, so anything reading the epoch
    # fails with UndefinedColumn. That was harmless only while nothing read
    # it, which is exactly the kind of latency a fixture builds into a suite.
    _alembic(url, "upgrade", "head")


def _fact(source, target, text, *, hint=None, relation="relates_to"):
    f = {
        "source": source, "target": target, "relation_type": relation,
        "confidence": "extracted", "fact": text,
    }
    if hint is not None:
        f["causal_hint"] = hint
    return f


def _seed(conn, group: str) -> HashEmbedder:
    """A store with every shape the three multi-hop readers care about.

    Written as one connected causal region, one island, one contradiction and
    one supersession, because the differences between the CSR and the SQL -
    if there are any - live at exactly those joints: the orientation fold,
    an unreachable component, a symmetric link that must not be walked, and a
    retracted edge that must disappear from one as-of and not another.
    """
    embedder = HashEmbedder()
    # Ten entities, named by what they are so a failure reads as a sentence:
    # outage, rollback, revert, postmortem, latency, deploy, cache, quiet and
    # the two island nodes. They are created by resolution as the facts below
    # name them.
    facts = [
        # A causal region, deliberately mixing the two orientations so the
        # CASE in `_causal_step` is exercised in both directions.
        _fact("deploy", "outage", "the deploy led to the outage", hint="led_to"),
        _fact("outage", "rollback", "the outage led to a rollback", hint="led_to"),
        _fact("postmortem", "rollback", "the postmortem was caused by the rollback",
              hint="caused_by"),
        _fact("latency", "outage", "the outage was enabled by latency",
              hint="enabled_by"),
        _fact("revert", "deploy", "the revert was blocked by the deploy",
              hint="blocked_by"),
        # Symmetric, so it is reported beside a chain and never walked.
        _fact("cache", "outage", "the cache story contradicts the outage story",
              hint="contradicts"),
        # Associative, so it expands but never links.
        _fact("outage", "quiet", "the outage happened during a quiet week"),
        _fact("deploy", "cache", "the deploy touched the cache"),
        # A component nothing above reaches.
        _fact("island-a", "island-b", "the island is unrelated to all of it"),
    ]
    for i, fact in enumerate(facts):
        write_episode(
            conn, group, f"{group}-sess-{i}",
            [{"name": fact["source"], "type": "thing"},
             {"name": fact["target"], "type": "thing"}],
            [fact], {}, embedder, assume_new=True,
        )
    # One supersession, which sets t_invalid on the first write and t_valid on
    # the second - the only way a retracted edge enters the store.
    write_episode(
        conn, group, f"{group}-sess-revised",
        [{"name": "outage", "type": "thing"}, {"name": "quiet", "type": "thing"}],
        [_fact("outage", "quiet", "the outage happened during a busy week")],
        {}, embedder, assume_new=False,
    )
    return embedder


@pytest.fixture
def seeded(migrated_db, tmp_path):
    """A seeded store, backfilled into 0039's tables, with its CSR built.

    One fixture rather than one per test: the rebackfill is two alembic runs
    and the seed is eleven episodes, so sharing it keeps the file's runtime
    in seconds rather than minutes.
    """
    with connect(migrated_db) as conn:
        _seed(conn, GROUP)
        _seed(conn, OTHER)
    _rebackfill(migrated_db)
    with connect(migrated_db) as conn:
        conn.execute('SET search_path = ag_catalog, "$user", public')
        build_graph_scope(conn, tmp_path, GROUP)
        build_graph_scope(conn, tmp_path, OTHER)
        yield conn, tmp_path


def _nodes(conn, group: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT name, node_id::text FROM public.graph_node WHERE group_id = %s",
        (group,),
    ).fetchall()
    return {str(name): str(nid) for name, nid in rows}


def _edges(conn, group: str) -> list[str]:
    rows = conn.execute(
        "SELECT edge_id::text FROM public.graph_edge WHERE group_id = %s "
        "ORDER BY edge_id",
        (group,),
    ).fetchall()
    return [str(r[0]) for r in rows]


# --- the builder ---------------------------------------------------------


def test_the_csr_holds_exactly_the_scopes_rows(seeded):
    conn, root = seeded
    with ScopeGraph.open(root, GROUP) as g:
        assert [str(e) for e in g.edge_ids] == _edges(conn, GROUP)
        assert sorted(str(n) for n in g.node_ids) == sorted(
            _nodes(conn, GROUP).values()
        )


def test_the_csr_holds_only_its_own_scope(seeded):
    """The partition IS the predicate. `across.py` today ASSERTS that no
    returned edge belongs to an unauthorised scope and raises ScopeViolation;
    with a per-scope structure that check becomes impossible to fail rather
    than checked, which is strictly better - but only if it is true."""
    conn, root = seeded
    other = set(_edges(conn, OTHER))
    with ScopeGraph.open(root, GROUP) as g:
        assert not ({str(e) for e in g.edge_ids} & other)
    assert {g for g, _ in graph_scopes(conn)} >= {GROUP, OTHER}


def test_a_freshly_built_scope_reports_no_delta(seeded):
    """The watermark is backdated by WATERMARK_LAG, so a delta keyed on
    timestamps would report every write of the preceding minute as drift -
    an alert that fires on success. This one compares id sets."""
    conn, root = seeded
    import time

    assert delta(conn, root, GROUP, now=int(time.time())).is_empty


def test_a_fact_written_after_the_build_shows_up_as_a_delta(seeded):
    """And the structure says so rather than quietly answering from a graph
    that is missing an edge - which, unlike a missing vector, can mean a
    chain that does not exist."""
    conn, root = seeded
    import time

    write_episode(
        conn, GROUP, "later",
        [{"name": "outage", "type": "thing"}, {"name": "pager", "type": "thing"}],
        [_fact("outage", "pager", "the outage woke the pager", hint="led_to")],
        {}, HashEmbedder(), assume_new=True,
    )
    _rebackfill_inline(conn)
    d = delta(conn, root, GROUP, now=int(time.time()))
    assert d.added == 1 and d.removed == 0
    with ScopeGraph.open(root, GROUP) as g:
        assert not g.fresh_as_of(int(time.time()))


def _rebackfill_inline(conn) -> None:
    """Copy any AGE edge missing from `graph_edge` across, by hand.

    The write path still writes to AGE only - 0039 deliberately changed
    nothing about it - so a fact written after the backfill exists in one
    half and not the other. Re-running alembic here would need the
    connection closed; this is the same three columns the delta looks at.
    """
    conn.execute(
        """
        INSERT INTO public.graph_node (node_id, group_id, name, type)
        SELECT n.id::text::bigint,
               n.properties ->> '"group_id"'::agtype,
               n.properties ->> '"name"'::agtype,
               COALESCE(n.properties ->> '"type"'::agtype, 'thing')
          FROM echo_memory."Node" n
        ON CONFLICT (node_id) DO NOTHING
        """
    )
    conn.execute(
        """
        INSERT INTO public.graph_edge (
            edge_id, group_id, start_id, end_id, relation_type, fact,
            confidence, causal_hint, t_valid, t_invalid, project, agent_id)
        SELECT e.id::text::bigint,
               e.properties ->> '"group_id"'::agtype,
               e.start_id::text::bigint,
               e.end_id::text::bigint,
               COALESCE(e.properties ->> '"relation_type"'::agtype, 'relates_to'),
               COALESCE(e.properties ->> '"fact"'::agtype, ''),
               COALESCE(e.properties ->> '"confidence"'::agtype, 'extracted'),
               e.properties ->> '"causal_hint"'::agtype,
               COALESCE((e.properties ->> '"t_valid"'::agtype)::bigint, 0),
               (e.properties ->> '"t_invalid"'::agtype)::bigint,
               e.properties ->> '"project"'::agtype,
               e.properties ->> '"agent_id"'::agtype
          FROM echo_memory."FACT" e
        ON CONFLICT (edge_id) DO NOTHING
        """
    )


# --- causality.py --------------------------------------------------------


def test_every_causal_step_matches_in_both_directions(seeded):
    """The orientation fold, which is the one piece of semantics a CSR built
    on raw start/end adjacency cannot serve: `(A)-[led_to]->(B)` and
    `(B)-[caused_by]->(A)` are one claim written from opposite ends, and
    walking the arrow follows one and misses the other."""
    conn, root = seeded
    nodes = _nodes(conn, GROUP)
    checked = rows = 0
    with ScopeGraph.open(root, GROUP) as g:
        for name, nid in sorted(nodes.items()):
            for upstream in (True, False):
                want = causality._causal_step(conn, GROUP, [nid], upstream)
                got = [
                    (str(e), str(a), str(b), hint)
                    for e, a, b, hint in g.causal_step([int(nid)], upstream=upstream)
                ]
                assert got == want, (name, upstream)
                checked += 1
                rows += len(want)
    # Not vacuous: the AGE arm has to return real hops, or "they agree" only
    # says both are empty. Measured on this fixture, 2026-12-03: ten edges,
    # five of them hinted, ten entities, 20 (entity, direction) pairs
    # producing 10 hops in total.
    assert checked == 2 * len(nodes) >= 20
    assert rows >= 10, f"the AGE arm returned {rows} hops; nothing was compared"


def test_a_step_from_every_subset_of_the_frontier_matches(seeded):
    """One node at a time is the easy case. A walk's frontier is a SET, and
    an edge reachable from two frontier nodes at once is where a CSR
    double-counts and the SQL does not."""
    conn, root = seeded
    nodes = _nodes(conn, GROUP)
    pairs = [
        ("outage", "rollback"), ("outage", "deploy"), ("deploy", "revert"),
        ("outage", "island-a"), ("quiet", "cache"),
    ]
    with ScopeGraph.open(root, GROUP) as g:
        for a, b in pairs:
            ids = [nodes[a], nodes[b]]
            for upstream in (True, False):
                want = causality._causal_step(conn, GROUP, sorted(ids), upstream)
                got = [
                    (str(e), str(x), str(y), h)
                    for e, x, y, h in g.causal_step(
                        [int(i) for i in ids], upstream=upstream
                    )
                ]
                assert got == want, (a, b, upstream)


def test_the_whole_walk_matches_at_every_hop_budget(seeded):
    """`_walk` is the reader with the most moving parts: two sets, a cycle
    break and a `came_from` chain reconstruction. Reproducing it means being
    it, so this compares the chains themselves rather than their edge sets."""
    conn, root = seeded
    nodes = _nodes(conn, GROUP)
    compared = produced = longest = 0
    with ScopeGraph.open(root, GROUP) as g:
        for name, nid in sorted(nodes.items()):
            for upstream in (True, False):
                for hops in (1, 2, 3, causality.MAX_HOPS):
                    want = causality._walk(conn, GROUP, [nid], upstream, hops)
                    got = [
                        [(str(e), h) for e, h in chain]
                        for chain in g.causal_chains(
                            [int(nid)], upstream=upstream, max_hops=hops
                        )
                    ]
                    assert got == want, (name, upstream, hops)
                    compared += 1
                    produced += len(want)
                    longest = max([longest, *(len(c) for c in want)])
    assert compared >= 80
    # Same reason, and one more: a walk that only ever produces one-link
    # chains does not exercise came_from at all. Measured on this fixture,
    # 2026-12-03: 80 comparisons, 62 chains, longest 3 links.
    assert produced >= 62, f"the AGE arm produced {produced} chains"
    assert longest >= 3, f"the longest chain compared was {longest} links"


def test_a_walk_from_several_anchors_matches(seeded):
    """`trace_cause` seeds from up to `MAX_ANCHORS` entities at once, so the
    multi-seed frontier is the shape that actually runs."""
    conn, root = seeded
    nodes = _nodes(conn, GROUP)
    seeds = [nodes["outage"], nodes["rollback"], nodes["island-a"]]
    with ScopeGraph.open(root, GROUP) as g:
        for upstream in (True, False):
            want = causality._walk(conn, GROUP, seeds, upstream,
                                   causality.DEFAULT_MAX_HOPS)
            got = [
                [(str(e), h) for e, h in chain]
                for chain in g.causal_chains(
                    [int(s) for s in seeds], upstream=upstream,
                    max_hops=causality.DEFAULT_MAX_HOPS,
                )
            ]
            assert got == want, upstream


def test_contradictions_match(seeded):
    conn, root = seeded
    nodes = _nodes(conn, GROUP)
    found = 0
    with ScopeGraph.open(root, GROUP) as g:
        for name, nid in sorted(nodes.items()):
            want = causality._contradictions(conn, GROUP, [nid])
            got = [str(e) for e in g.contradictions([int(nid)])]
            assert got == want, name
            found += len(want)
        every = sorted(nodes.values())
        assert [str(e) for e in g.contradictions([int(n) for n in every])] == \
            causality._contradictions(conn, GROUP, every)
    assert found == 2, f"{found} contradiction hits compared, measured 2"


# --- query_memory._graph_candidates --------------------------------------


def test_depth_one_expansion_matches_for_every_seed(seeded):
    conn, root = seeded
    edges = _edges(conn, GROUP)
    with ScopeGraph.open(root, GROUP) as g:
        produced = 0
        for seed in edges:
            want = _graph_candidates(conn, GROUP, [seed], 50)
            got = [str(e) for e in g.expand([int(seed)], 50)]
            assert got == want, seed
            produced += len(want)
        assert produced >= 35, f"the AGE arm expanded to {produced} candidates"


def test_depth_one_expansion_matches_for_a_ranked_seed_list(seeded):
    """Seed RANK is the thing most likely to differ: a neighbour reached from
    several seeds takes the best seed's position, and a neighbour of one seed
    orders by edge id within it."""
    conn, root = seeded
    edges = _edges(conn, GROUP)
    with ScopeGraph.open(root, GROUP) as g:
        for seeds in (edges[:3], edges[:5], list(reversed(edges[:5])), edges):
            for limit in (1, 3, 50):
                want = _graph_candidates(conn, GROUP, seeds, limit)
                got = [str(e) for e in g.expand([int(s) for s in seeds], limit)]
                assert got == want, (seeds, limit)


def test_depth_one_expansion_matches_as_of_a_past_instant(seeded):
    """The supersession is the point: one edge is live now and was live then
    under a different id, so an as-of expansion that got the predicate wrong
    returns a different neighbour set rather than an error."""
    conn, root = seeded
    edges = _edges(conn, GROUP)
    moments = _supersession_moments(conn)
    with ScopeGraph.open(root, GROUP) as g:
        for as_of in moments:
            want = _graph_candidates(conn, GROUP, edges[:5], 50, as_of)
            got = [str(e) for e in g.expand([int(s) for s in edges[:5]], 50,
                                            as_of=as_of)]
            assert got == want, as_of


def _supersession_moments(conn) -> list[int]:
    """Instants either side of every t_valid and t_invalid in the scope.

    Boundary parity is not something a random instant finds: the predicate is
    `t_valid <= T AND t_invalid > T`, so the only instants that can disagree
    are the stamps themselves and their neighbours.
    """
    rows = conn.execute(
        "SELECT t_valid, t_invalid FROM public.graph_edge WHERE group_id = %s",
        (GROUP,),
    ).fetchall()
    stamps = {int(tv) for tv, _ in rows} | {
        int(ti) for _, ti in rows if ti is not None
    }
    moments = {s + d for s in stamps for d in (-1, 0, 1)}
    # And T_OPEN itself, which is not a stamp in Postgres - it is how the CSR
    # SPELLS the NULL that Postgres stores. `t_invalid > as_of` alone is false
    # for exactly the open rows at this instant, so every live edge would
    # vanish from the CSR arm while the SQL arm, which has an IS NULL clause,
    # returns all of them. `live_clause_sql` interpolates the instant as an
    # integer, so the SQL side takes it unchanged.
    moments |= {int(T_OPEN), int(T_OPEN) - 1}
    return sorted(moments)


# --- authored.py ---------------------------------------------------------


def test_authored_expansion_matches_for_every_seed(seeded):
    """Two hops in one statement: seeds -> entities -> authored link ->
    far entity -> facts there, tiered. The tier is a ranking decision and the
    far node is a CASE, so there are two places for this to drift."""
    conn, root = seeded
    edges = _edges(conn, GROUP)
    with ScopeGraph.open(root, GROUP) as g:
        produced = 0
        for seed in edges:
            want = authored.candidates(conn, GROUP, [seed], 50)
            got = [str(e) for e in g.authored_candidates([int(seed)], 50)]
            assert got == want, seed
            produced += len(want)
        assert produced >= 59, f"the AGE arm authored {produced} candidates"


def test_authored_expansion_matches_for_a_ranked_seed_list(seeded):
    conn, root = seeded
    edges = _edges(conn, GROUP)
    with ScopeGraph.open(root, GROUP) as g:
        for seeds in (edges[:3], edges[:6], list(reversed(edges[:6]))):
            for limit in (2, 50):
                want = authored.candidates(conn, GROUP, seeds, limit)
                got = [
                    str(e) for e in g.authored_candidates(
                        [int(s) for s in seeds], limit
                    )
                ]
                assert got == want, (seeds, limit)


def test_authored_expansion_matches_as_of_a_past_instant(seeded):
    conn, root = seeded
    edges = _edges(conn, GROUP)
    with ScopeGraph.open(root, GROUP) as g:
        for as_of in _supersession_moments(conn):
            want = authored.candidates(conn, GROUP, edges[:6], 50, as_of)
            got = [
                str(e) for e in g.authored_candidates(
                    [int(s) for s in edges[:6]], 50, as_of=as_of
                )
            ]
            assert got == want, as_of


# --- degree, centrality and orphans --------------------------------------


def test_degree_matches_the_centrality_the_scratchpad_ranks_by(seeded):
    """`scratchpad.py` ranks by `deg(start) + deg(end)` over the live subset,
    and centrality is its primary sort key - so an off-by-one on one node
    reorders the whole page."""
    conn, root = seeded
    facts = scratchpad.scratchpad(conn, GROUP, limit=100)
    assert facts, "the fixture wrote nothing the scratchpad can rank"
    edge_ends = {
        str(r[0]): (int(r[1]), int(r[2]))
        for r in conn.execute(
            "SELECT edge_id::text, start_id, end_id FROM public.graph_edge "
            "WHERE group_id = %s",
            (GROUP,),
        ).fetchall()
    }
    with ScopeGraph.open(root, GROUP) as g:
        for fact in facts:
            start, end = edge_ends[fact["fact_id"]]
            mine = int(g.degree([start])[0]) + int(g.degree([end])[0])
            assert mine == fact["centrality"], fact["fact_id"]


def test_degree_matches_as_of_a_past_instant(seeded):
    conn, root = seeded
    edge_ends = {
        str(r[0]): (int(r[1]), int(r[2]))
        for r in conn.execute(
            "SELECT edge_id::text, start_id, end_id FROM public.graph_edge "
            "WHERE group_id = %s",
            (GROUP,),
        ).fetchall()
    }
    with ScopeGraph.open(root, GROUP) as g:
        for as_of in _supersession_moments(conn):
            facts = scratchpad.scratchpad(conn, GROUP, limit=100, as_of=as_of)
            for fact in facts:
                start, end = edge_ends[fact["fact_id"]]
                mine = int(g.degree([start], as_of=as_of)[0]) + int(
                    g.degree([end], as_of=as_of)[0]
                )
                assert mine == fact["centrality"], (fact["fact_id"], as_of)


def test_orphans_match_for_every_erasure_of_one_node(seeded):
    """Degree-after-deletion. Note what `_orphans` does NOT do: it applies no
    live filter, because a superseded edge is still a row and deleting its
    node would orphan that row. A CSR that helpfully filtered to the live
    subset would delete entities history still points at."""
    conn, root = seeded
    nodes = _nodes(conn, GROUP)
    orphaned = 0
    with ScopeGraph.open(root, GROUP) as g:
        for name, nid in sorted(nodes.items()):
            incident = erasure._incident_edges(conn, GROUP, nid)
            touched = erasure._touched_nodes(conn, incident) if incident else []
            want = erasure._orphans(conn, GROUP, sorted(touched), incident)
            got = [str(n) for n in g.orphans(
                [int(t) for t in sorted(touched)],
                erased=[int(e) for e in incident],
            )]
            assert sorted(got) == sorted(want), name
            orphaned += len(want)
    assert orphaned >= 16, f"only {orphaned} orphans were compared"


def test_orphans_match_when_the_whole_scope_is_erased(seeded):
    """Scope erasure is the case where everything is an orphan, and it is the
    one an off-by-one in the exclusion set would hide."""
    conn, root = seeded
    nodes = sorted(_nodes(conn, GROUP).values())
    edges = _edges(conn, GROUP)
    want = erasure._orphans(conn, GROUP, nodes, edges)
    with ScopeGraph.open(root, GROUP) as g:
        got = [str(n) for n in g.orphans([int(n) for n in nodes],
                                         erased=[int(e) for e in edges])]
    assert sorted(got) == sorted(want) == nodes


def test_an_island_is_not_reachable_from_the_causal_region(seeded):
    """A component nothing reaches must stay unreached. Written out because
    a traversal bug that over-reaches - a wrong indptr slice, a frontier that
    leaks - shows up here as an answer rather than as an error."""
    conn, root = seeded
    nodes = _nodes(conn, GROUP)
    with ScopeGraph.open(root, GROUP) as g:
        chains = g.causal_chains([int(nodes["outage"])], upstream=False,
                                 max_hops=causality.MAX_HOPS)
        reached = {e for chain in chains for e, _ in chain}
        island = {
            int(r[0]) for r in conn.execute(
                "SELECT edge_id FROM public.graph_edge WHERE group_id = %s "
                "AND fact LIKE %s", (GROUP, "the island%"),
            ).fetchall()
        }
        assert island and not (reached & island)
