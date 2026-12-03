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

import pytest
from hash_embedder import HashEmbedder

from echo_memory.index import config as index_config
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


def _both(conn, embedder, tmp_path, monkeypatch, subject, **kw):
    """The same call with the CSR off, then on."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
    assert not index_config.enabled()
    sql = causality.trace_cause(conn, GROUP, subject, embedder, **kw)

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    assert index_config.enabled()
    csr = causality.trace_cause(conn, GROUP, subject, embedder, **kw)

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

        sql, csr = _both(
            conn, embedder, tmp_path, monkeypatch, "the Friday revenue dip",
            direction="upstream", max_hops=6,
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
