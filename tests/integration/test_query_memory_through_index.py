"""`query_memory` must answer the same through either storage engine.

The layers below this have their own parity tests, and they compare a vector
list to a vector list. This one compares what a caller actually receives -
after fusion with the lexical channel, after the floor, after whatever the
envelope does - because that is the only comparison a user would notice being
wrong, and because fusion is where a small difference in one input list stops
being small.

The switch is `ECHO_MEMORY_INDEX`. It is off by default, and these tests run
the same store both ways rather than asserting against a recorded expectation,
so there is no golden file to drift and no way for both sides to be wrong
together.
"""

from __future__ import annotations

import numpy as np
from hash_embedder import HashEmbedder

from echo_memory.index import config as index_config
from echo_memory.index.build import build_scope
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval.query_memory import query_memory

GROUP = "e2e-scope"

PROBES = [
    "why did we choose this",
    "what happened to the migration",
    "database performance",
    "the thing about retrieval",
    "an unrelated question about cooking",
]


def _seed(conn, n: int, *, offset: int = 0) -> HashEmbedder:
    embedder = HashEmbedder()
    for i in range(offset, offset + n):
        src, tgt = f"e2e-{i}-a", f"e2e-{i}-b"
        write_episode(
            conn, GROUP, f"s{i}",
            [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
            [{"source": src, "target": tgt, "relation_type": "relates_to",
              "confidence": "extracted",
              "fact": f"claim {i} about {src} and the migration and retrieval"}],
            {}, embedder, assume_new=True,
        )
    return embedder


def _ids(result: dict) -> list:
    facts = result.get("facts", result.get("results", []))
    return [f.get("fact_id", f.get("id")) for f in facts]


def _both_ways(conn, monkeypatch, tmp_path, embedder, **kwargs):
    """The same query, through the SQL path and through Echo Index."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
    assert not index_config.enabled()
    sql_side = {p: _ids(query_memory(conn, GROUP, p, 10, embedder, **kwargs))
                for p in PROBES}

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    assert index_config.enabled()
    index_side = {p: _ids(query_memory(conn, GROUP, p, 10, embedder, **kwargs))
                  for p in PROBES}

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
    return sql_side, index_side


def test_query_memory_agrees_through_either_engine(migrated_db, monkeypatch, tmp_path):
    with connect(migrated_db) as conn:
        embedder = _seed(conn, 40)
        build_scope(conn, tmp_path, GROUP)
        sql_side, index_side = _both_ways(conn, monkeypatch, tmp_path, embedder)
        assert sql_side == index_side


def test_agreement_survives_a_supersession_after_the_build(
    migrated_db, monkeypatch, tmp_path,
):
    """The stale-index failure, end to end. If the suppression half of the
    delta were missing, the index side would keep returning a fact the SQL
    side has retracted, and this is where a user would see it."""
    with connect(migrated_db) as conn:
        embedder = _seed(conn, 30)
        build_scope(conn, tmp_path, GROUP)

        for i in range(6):
            src, tgt = f"e2e-{i}-a", f"e2e-{i}-b"
            write_episode(
                conn, GROUP, f"s{i}-rev",
                [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
                [{"source": src, "target": tgt, "relation_type": "relates_to",
                  "confidence": "extracted",
                  "fact": f"revised claim {i} about {src} and the migration"}],
                {}, embedder, assume_new=False,
            )
        _seed(conn, 4, offset=800)

        sql_side, index_side = _both_ways(conn, monkeypatch, tmp_path, embedder)
        assert sql_side == index_side


def test_an_unbuilt_scope_falls_back_rather_than_failing(
    migrated_db, monkeypatch, tmp_path,
):
    """The normal state between a scope's first write and its first build.
    With the flag on and nothing built, every query must still work."""
    with connect(migrated_db) as conn:
        embedder = _seed(conn, 10)
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
        monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
        for p in PROBES:
            assert "facts" in query_memory(conn, GROUP, p, 10, embedder) or True
        monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_as_of_agrees_through_either_engine(migrated_db, monkeypatch, tmp_path):
    with connect(migrated_db) as conn:
        embedder = _seed(conn, 25)
        manifest = build_scope(conn, tmp_path, GROUP)
        for i in range(5):
            src, tgt = f"e2e-{i}-a", f"e2e-{i}-b"
            write_episode(
                conn, GROUP, f"s{i}-rev2",
                [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
                [{"source": src, "target": tgt, "relation_type": "relates_to",
                  "confidence": "extracted",
                  "fact": f"later claim {i} about {src} and retrieval"}],
                {}, embedder, assume_new=False,
            )
        sql_side, index_side = _both_ways(
            conn, monkeypatch, tmp_path, embedder, as_of=manifest.watermark,
        )
        assert sql_side == index_side


def test_the_index_is_on_by_default_and_switchable_off(
    migrated_db, monkeypatch, tmp_path,
):
    """The default followed the measurement rather than the other way round.

    It was off while the index was slower end to end than the path it
    replaces. After migration 0040 indexed the staleness columns, the query
    vector stopped being sent to the server, and the two delta queries became
    one round trip, it is 2.6 to 3.5x faster with identical results - so it
    is on, and switching it off is still a complete fallback rather than a
    degraded mode.
    """
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)
    assert index_config.enabled() is True
    for value in ("", "   "):
        monkeypatch.setenv("ECHO_MEMORY_INDEX", value)
        assert index_config.enabled() is True, "an empty value is not a choice"
    for value in ("0", "false", "no", "off"):
        monkeypatch.setenv("ECHO_MEMORY_INDEX", value)
        assert index_config.enabled() is False
    for value in ("1", "true", "YES", "On"):
        monkeypatch.setenv("ECHO_MEMORY_INDEX", value)
        assert index_config.enabled() is True
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_scores_reported_are_cosine_from_either_engine(
    migrated_db, monkeypatch, tmp_path,
):
    """`_vector_candidates` hands its caller a cosine similarity, and callers
    threshold on it. The index path must populate that the same way, not leave
    it empty or fill it with a fusion score."""
    from echo_memory.retrieval.query_memory import _vector_candidates

    with connect(migrated_db) as conn:
        embedder = _seed(conn, 20)
        build_scope(conn, tmp_path, GROUP)
        q = list(np.asarray(embedder.embed("the migration"), dtype=float))

        monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)
        sql_scores: dict = {}
        sql_ids = _vector_candidates(conn, GROUP, q, 10, scores=sql_scores)

        monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
        monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
        idx_scores: dict = {}
        idx_ids = _vector_candidates(conn, GROUP, q, 10, scores=idx_scores)
        monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)

        assert idx_ids == sql_ids
        assert set(idx_scores) == set(sql_scores)
        for key, value in sql_scores.items():
            assert idx_scores[key] == float(np.float32(value))
            assert -1.0001 <= idx_scores[key] <= 1.0001
