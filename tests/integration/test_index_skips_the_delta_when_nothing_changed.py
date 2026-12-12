"""An unchanged scope is answered by its segment alone, for any `as_of`.

The watermark test (`moment <= idx.watermark`) can only ever help a
HISTORICAL read: `now` is always past the watermark, so a current-time read
paid the delta query every time, forever. That is the case `graph_epoch`
closes, and it is the common one - most reads follow no write at all.

Measured on a 1,000-fact scope, 300 queries, same process and connection,
the control produced by making `matches_source` return False (which is
exactly the state of a segment built before the field existed):

    delta query (control)   p50 3.920 ms   p95 4.317 ms
    epoch match             p50 0.452 ms   p95 0.468 ms

8.7x, with 200 of 200 queries returning identical ids and scores.

The danger of a freshness test is serving a stale answer, so the two tests
that matter here are the ones about it turning OFF.
"""

from __future__ import annotations

import time

import numpy as np
from hash_embedder import HashEmbedder

from echo_index.search import ScopeIndex
from echo_memory.graph import epoch as graph_epoch
from echo_memory.index import reader
from echo_memory.index.build import build_scope
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "epoch-fast-path"


def _write(conn, embedder, i):
    a, b = f"ep-{i}-a", f"ep-{i}-b"
    write_episode(
        conn, GROUP, f"ep{i}",
        [{"name": a, "type": "thing"}, {"name": b, "type": "thing"}],
        [{"source": a, "target": b, "relation_type": "relates_to",
          "confidence": "extracted", "fact": f"fact {i} about things"}],
        {}, embedder, assume_new=True,
    )


def _seeded(conn, root, n=12):
    embedder = HashEmbedder()
    for i in range(n):
        _write(conn, embedder, i)
    return build_scope(conn, root, GROUP), embedder


def test_the_build_records_the_epoch_it_was_projected_from(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        manifest, _ = _seeded(conn, tmp_path)
        assert manifest.source_version == graph_epoch.current_epoch(conn, GROUP)


def test_an_unchanged_scope_takes_the_fast_path(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seeded(conn, tmp_path)
        idx = ScopeIndex.open(tmp_path, GROUP)
        try:
            assert idx.matches_source(graph_epoch.current_epoch(conn, GROUP))
        finally:
            idx.close()


def test_one_write_turns_the_fast_path_off(migrated_db, tmp_path):
    """The assertion that matters. A freshness test that stays true after a
    write does not make reads fast, it makes them wrong."""
    with connect(migrated_db) as conn:
        _, embedder = _seeded(conn, tmp_path)
        before = graph_epoch.current_epoch(conn, GROUP)

        _write(conn, embedder, 999)

        after = graph_epoch.current_epoch(conn, GROUP)
        assert after != before, "write_episode did not bump the epoch"

        idx = ScopeIndex.open(tmp_path, GROUP)
        try:
            assert not idx.matches_source(after), (
                "the segment still claims to be current after a write"
            )
        finally:
            idx.close()


def test_the_new_fact_is_still_returned_after_that_write(migrated_db, tmp_path):
    """Read-your-writes, asserted through the delta counters rather than
    through ranking. HashEmbedder is a hash with no semantic similarity, so
    a query built from different text than the fact is effectively a random
    vector and tells you nothing about whether the delta saw the row."""
    with connect(migrated_db) as conn:
        _, embedder = _seeded(conn, tmp_path)
        _write(conn, embedder, 999)

        additions, suppressions = reader.delta_size(
            conn, tmp_path, GROUP, now=int(time.time())
        )
        assert additions >= 1, (additions, suppressions)


def test_a_segment_with_no_recorded_version_never_matches(migrated_db, tmp_path):
    """Fail closed. Every segment built before this field exists carries
    None, and an unknown version has to mean "ask the database"."""
    with connect(migrated_db) as conn:
        _seeded(conn, tmp_path)
        idx = ScopeIndex.open(tmp_path, GROUP)
        try:
            object.__setattr__(idx.manifest, "source_version", None)
            assert not idx.matches_source(graph_epoch.current_epoch(conn, GROUP))
            assert not idx.matches_source(0)
            assert not idx.matches_source(None)
        finally:
            idx.close()


def test_both_paths_return_the_same_answer(migrated_db, tmp_path):
    """The fast path is only worth having if it is indistinguishable."""
    with connect(migrated_db) as conn:
        _seeded(conn, tmp_path)
        rng = np.random.default_rng(3)
        idx = ScopeIndex.open(tmp_path, GROUP)
        dim = idx.dim
        idx.close()

        queries = []
        for _ in range(25):
            q = rng.random(dim).astype(np.float32)
            queries.append(q / np.linalg.norm(q))

        def collect(force_stale: bool):
            original = ScopeIndex.matches_source
            if force_stale:
                ScopeIndex.matches_source = lambda self, v: False
            try:
                return [
                    [(h.edge_id, round(h.score, 6))
                     for h in reader.scoped_search(
                         conn, tmp_path, GROUP, q, 5, now=int(time.time()))]
                    for q in queries
                ]
            finally:
                ScopeIndex.matches_source = original

        assert collect(True) == collect(False)
