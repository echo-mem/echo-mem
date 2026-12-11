"""`trace_cause` must answer the same through either graph engine.

The CSR has its own parity suite against the SQL readers, function by
function. This is the layer above: what an MCP caller actually receives from
`trace_cause`, after anchoring, after the walk, after chains are made maximal
and rendered. That is the only comparison a user would notice being wrong.

Wired at `_causal_step`, which `_walk` calls once per hop, so every hop of
every chain moves with one swap - and so a test of the whole tool exercises
the swapped function the maximum number of times rather than once.
"""

from __future__ import annotations

import time
from contextlib import contextmanager

import pytest
from hash_embedder import HashEmbedder

from echo_memory.index import config as index_config
from echo_memory.index import graph_reader
from echo_memory.index.graph_build import build_graph_scope
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval import causality

GROUP = "tc-scope"

#: A chain, a fork off it, one link stated backwards, and a contradiction.
#: The backwards link is the point: `(A)-[led_to]->(B)` and
#: `(B)-[caused_by]->(A)` are the same claim, and a walk that trusted the
#: arrow would follow one and miss the other.
CHAIN = [
    ("a deploy dropped max_connections", "the connection pool exhausted", "led_to"),
    ("the connection pool exhausted", "checkout timed out", "led_to"),
    ("checkout timed out", "the Friday revenue dip", "led_to"),
    ("the connection pool exhausted", "the oncall page at 02:00", "led_to"),
    ("the Friday revenue dip", "a rollback was ordered", "caused_by"),
    ("checkout timed out", "the CDN was blamed", "contradicts"),
]


def _seed(conn) -> HashEmbedder:
    embedder = HashEmbedder()
    for i, (src, tgt, hint) in enumerate(CHAIN):
        write_episode(
            conn, GROUP, f"tc-{i}",
            [{"name": src, "type": "event"}, {"name": tgt, "type": "outcome"}],
            [{"source": src, "target": tgt, "relation_type": "caused",
              "confidence": "extracted", "causal_hint": hint,
              "fact": f"{src} -> {tgt}"}],
            {}, embedder, assume_new=True,
        )
    return embedder



class _Served:
    def __init__(self) -> None:
        self.calls = 0
        self.hits = 0


@contextmanager
def _counting_csr():
    """Count how often the CSR actually answers, rather than is asked."""
    seen = _Served()
    original = graph_reader.causal_step

    def counting(*a, **kw):
        out = original(*a, **kw)
        seen.calls += 1
        if out is not None:
            seen.hits += 1
        return out

    graph_reader.causal_step = counting
    try:
        yield seen
    finally:
        graph_reader.causal_step = original


def _both(conn, embedder, tmp_path, monkeypatch, subject, *, expect_csr=True, **kw):
    """The same call with the CSR off, then on.

    `expect_csr` is the part that makes this file mean anything. Comparing the
    two answers proves nothing on its own: when `graph_reader.causal_step`
    returns None the caller falls back to the same SQL the first half ran, so
    a CSR that never executes passes every assertion in this file.

    That was not hypothetical. Instrumented on 2026-12-07, this file consulted
    the CSR 94 times across 16 passing tests and it served 0 of them, because
    `build_graph_scope` records its watermark 60 seconds behind the snapshot
    and `_causal_step` asks about `now`, so `fresh_as_of(now)` is false by
    construction. Sixteen green tests comparing SQL against SQL.

    So the CSR path is counted, and requiring a hit is the default. It was
    briefly the opposite, with a pin recording that the CSR served 0 of 94;
    migration 0042 and the epoch closed that, the pin failed as it was built
    to, and this default was inverted as the pin instructed. Leaving it False
    would have turned a temporary fact into a permanent excuse.
    """
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
    assert not index_config.enabled()
    sql = causality.trace_cause(conn, GROUP, subject, embedder, **kw)

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    assert index_config.enabled()
    with _counting_csr() as served:
        csr = causality.trace_cause(conn, GROUP, subject, embedder, **kw)
    if expect_csr:
        assert served.hits > 0, (
            "the CSR answered nothing, so this test compared the SQL path against itself. "
            f"It was consulted {served.calls} time(s) and returned None every time - check "
            "the segment was built for this scope and that it is fresh for the moment asked."
        )

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
    return sql, csr


def _ids(result, key):
    return [[f["fact_id"] for f in chain] for chain in result.get(key, [])]


@pytest.mark.parametrize("direction", ["upstream", "downstream", "both"])
@pytest.mark.parametrize("max_hops", [1, 2, 3, 6])
def test_identical_chains_in_every_direction_and_budget(
    migrated_db, tmp_path, monkeypatch, direction, max_hops,
):
    with connect(migrated_db) as conn:
        embedder = _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)
        sql, csr = _both(
            conn, embedder, tmp_path, monkeypatch, "checkout timed out",
            direction=direction, max_hops=max_hops,
        )

    assert _ids(sql, "causes") == _ids(csr, "causes")
    assert _ids(sql, "effects") == _ids(csr, "effects")
    assert sql.get("contradictions") == csr.get("contradictions")
    # Not vacuous: at least one arm has to have found something.
    assert _ids(sql, "causes") or _ids(sql, "effects")


def test_the_three_hop_chain_comes_back_whole(
    migrated_db, tmp_path, monkeypatch,
):
    """The reason multi-hop exists. Walking back from the outcome should
    reach the deploy, three links away, through both engines."""
    with connect(migrated_db) as conn:
        embedder = _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)
        sql, csr = _both(
            conn, embedder, tmp_path, monkeypatch, "the Friday revenue dip",
            direction="upstream", max_hops=3,
        )

    deepest = max((len(c) for c in _ids(sql, "causes")), default=0)
    assert deepest >= 3, f"the fixture did not build a 3-hop chain: {sql}"
    assert _ids(sql, "causes") == _ids(csr, "causes")

    texts = " | ".join(
        f["fact"] for chain in csr.get("causes", []) for f in chain
    )
    assert "a deploy dropped max_connections" in texts


def test_a_backwards_link_traverses_the_same_way(
    migrated_db, tmp_path, monkeypatch,
):
    """`caused_by` puts the cause at the target. If the CSR mirrored
    CAUSE_IS_SOURCE wrongly it would walk this one edge the other way, and
    the two engines would disagree on exactly one chain."""
    with connect(migrated_db) as conn:
        embedder = _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)
        sql, csr = _both(
            conn, embedder, tmp_path, monkeypatch, "a rollback was ordered",
            direction="both", max_hops=3,
        )
    assert _ids(sql, "causes") == _ids(csr, "causes")
    assert _ids(sql, "effects") == _ids(csr, "effects")


def test_contradictions_match(migrated_db, tmp_path, monkeypatch):
    with connect(migrated_db) as conn:
        embedder = _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)
        sql, csr = _both(
            conn, embedder, tmp_path, monkeypatch, "checkout timed out",
            direction="both", max_hops=2,
        )
    assert sql.get("contradictions") == csr.get("contradictions")
    assert sql.get("contradictions"), "the fixture recorded no contradiction"


def test_a_write_since_the_build_falls_back_rather_than_answering_short(
    migrated_db, tmp_path, monkeypatch,
):
    """The contract that makes this safe. An edge added after the watermark
    creates a path rather than reordering one, so there is no delta to apply
    and a stale CSR must not answer at all.

    If it did, the new chain would simply be absent, and an absent causal
    chain reads as "nobody asserted a cause" rather than as a fault.
    """
    with connect(migrated_db) as conn:
        embedder = _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)
        time.sleep(1.1)

        # The index is switched off across this write so that it does NOT
        # auto-rebuild, which is what leaves the segment stale. That is not a
        # contrivance: `maintain.AUTO_BUILD_MAX` is 5,000, and a scope larger
        # than that does not project on the write path at all - "spending six
        # seconds projecting a 132,000-row scope inside somebody's
        # write_episode is not a trade to make on their behalf". Both of the
        # real scopes this engine serves are above that line, so a stale
        # segment is their normal state between operator builds, and this is
        # the case worth testing.
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")

        # A new link extending the chain one hop further back.
        write_episode(
            conn, GROUP, "tc-late",
            [{"name": "a config typo in the helm chart", "type": "event"},
             {"name": "a deploy dropped max_connections", "type": "event"}],
            [{"source": "a config typo in the helm chart",
              "target": "a deploy dropped max_connections",
              "relation_type": "caused", "confidence": "extracted",
              "causal_hint": "led_to",
              "fact": "a config typo in the helm chart -> a deploy dropped max_connections"}],
            {}, embedder, assume_new=True,
        )

        # The whole point of this test is that the CSR declines, so it is the
        # one place `expect_csr=False` is a statement rather than an excuse.
        sql, csr = _both(
            conn, embedder, tmp_path, monkeypatch, "the Friday revenue dip",
            direction="upstream", max_hops=6, expect_csr=False,
        )

    # The stale CSR declined, so both arms ran the same SQL and both see it.
    assert _ids(sql, "causes") == _ids(csr, "causes")
    texts = " | ".join(
        f["fact"] for chain in csr.get("causes", []) for f in chain
    )
    assert "a config typo in the helm chart" in texts, (
        "a fact written after the build is missing from the answer: the stale "
        "CSR answered instead of falling back"
    )


def test_the_csr_serves_a_current_time_read(migrated_db, tmp_path, monkeypatch):
    """The inverse of the pin this replaces.

    Before migration 0042 the CSR was consulted 94 times across this file and
    served 0, because freshness was `moment <= watermark` and the watermark is
    recorded behind the snapshot - so a read about `now` was stale by
    construction and always would be. Freshness is now the scope's epoch,
    which answers "has anything changed since the build" exactly, and when
    nothing has the structure is exact for any moment including now.
    """
    with connect(migrated_db) as conn:
        embedder = _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)

        monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
        monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
        with _counting_csr() as served:
            causality.trace_cause(conn, GROUP, CHAIN[0][0], embedder)

    assert served.calls > 0, "the CSR was not consulted; this test is measuring nothing"
    assert served.hits == served.calls, (
        f"the CSR served only {served.hits} of {served.calls} current-time reads. "
        "Freshness is the epoch now, so every one of them should have been served."
    )


def test_a_write_after_the_build_makes_the_csr_refuse(migrated_db, tmp_path, monkeypatch):
    """The epoch has to refuse as readily as it admits.

    A traversal cannot be patched: one edge written since the build can join
    two components and create a path no post-filter invents. So the whole
    value of the epoch is that it goes stale the instant anything changes, and
    a freshness test that only ever says yes is worse than the watermark it
    replaced.
    """
    with connect(migrated_db) as conn:
        embedder = _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
        monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))

        with _counting_csr() as before:
            causality.trace_cause(conn, GROUP, CHAIN[0][0], embedder)
        assert before.hits == before.calls and before.calls > 0

        # Off across the write, so nothing auto-rebuilds and the segment is
        # genuinely left behind. See the note in the test above: every scope
        # over AUTO_BUILD_MAX lives this way between operator builds.
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
        write_episode(
            conn, GROUP, "tc-late",
            [{"name": "Late", "type": "event"}, {"name": "Thing", "type": "outcome"}],
            [{"source": "Late", "target": "Thing", "relation_type": "caused",
              "confidence": "extracted", "causal_hint": "led_to",
              "fact": "Late -> Thing"}],
            {}, embedder, assume_new=True,
        )
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")

        with _counting_csr() as after:
            causality.trace_cause(conn, GROUP, CHAIN[0][0], embedder)

    assert after.calls > 0, "the CSR was not consulted after the write"
    assert after.hits == 0, (
        f"the CSR served {after.hits} of {after.calls} reads from a segment built before "
        "a write. A stale traversal invents paths; it must refuse."
    )


def test_a_segment_without_an_epoch_still_uses_the_watermark(migrated_db, tmp_path):
    """Old segments fail closed, not open.

    A segment written before 0042 carries no `source_version`. Treating an
    unknown version as a match is how a stale graph starts answering, so the
    reader falls back to the watermark for those - which refuses a
    current-time read, exactly as it did before.
    """
    from echo_graph import ScopeGraph

    with connect(migrated_db) as conn:
        _seed(conn)
        build_graph_scope(conn, tmp_path, GROUP)

    g = ScopeGraph.open(tmp_path, GROUP)
    assert g is not None
    with g:
        assert g.manifest.source_version is not None, "0042 should record one"
        assert g.matches_source(g.manifest.source_version) is True
        assert g.matches_source(g.manifest.source_version + 1) is False

    from echo_graph.csr import GraphManifest

    legacy = GraphManifest(
        group_id=GROUP, generation=1, segment="x", n_nodes=1, n_edges=1, watermark=1
    )
    assert legacy.source_version is None
    assert GraphManifest.from_json(legacy.to_json()).source_version is None
