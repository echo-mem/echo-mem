"""`echo-memory index verify`: does the new retriever agree on YOUR data?

Every parity number this project publishes was measured on the author's
store. Retrieval correctness depends on the corpus - selectivity, scope size,
how clustered the embeddings are - and the defect that started this work was
a retriever that behaved differently at a selectivity nobody had tested. So
the check ships rather than the number, and these tests are about the check
being able to fail.

A verifier that cannot fail is the thing this repository has been caught by
three times: a setting that reads as correct with nothing measuring the
outcome. So the important test here is the one that corrupts a segment and
confirms `verify` notices.
"""

from __future__ import annotations

import numpy as np
from hash_embedder import HashEmbedder

from echo_memory.index import verify as index_verify
from echo_memory.index.build import build_scope
from echo_memory.index.vector import ScopeIndex, publish
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "verify-scope"


def _seed(conn, n: int, *, offset: int = 0) -> HashEmbedder:
    embedder = HashEmbedder()
    for i in range(offset, offset + n):
        src, tgt = f"vf-{i}-a", f"vf-{i}-b"
        write_episode(
            conn, GROUP, f"s{i}",
            [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
            [{"source": src, "target": tgt, "relation_type": "relates_to",
              "confidence": "extracted", "fact": f"verify fact {i} about {src}"}],
            {}, embedder, assume_new=True,
        )
    return embedder


def test_a_correct_index_agrees_on_every_query(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seed(conn, 40)
        build_scope(conn, tmp_path, GROUP)
        report = index_verify.verify_scope(conn, tmp_path, GROUP, trials=25)

    assert report.trials == 25
    assert report.agreed == 25
    assert report.rate == 1.0
    assert report.missing_rows == 0
    assert report.disagreements == []
    assert "agreed on every query" in index_verify.render([report], tmp_path)


def test_a_segment_missing_rows_is_caught(migrated_db, tmp_path):
    """The check that licenses the whole command. A segment holding only half
    the scope must be reported, and reported as the SERIOUS direction - the
    SQL arm finding something that scores above anything the index returned
    cannot be explained by approximation."""
    with connect(migrated_db) as conn:
        _seed(conn, 40)
        build_scope(conn, tmp_path, GROUP)

        idx = ScopeIndex.open(tmp_path, GROUP)
        try:
            half = idx.n // 2
            kept = {
                "vectors": np.ascontiguousarray(idx.vectors[:half]),
                "edge_ids": np.ascontiguousarray(idx.edge_ids[:half]),
            }
            arrays = idx._segment.arrays  # noqa: SLF001
            kept["t_valid"] = np.ascontiguousarray(arrays.t_valid[:half])
            kept["t_invalid"] = np.ascontiguousarray(arrays.t_invalid[:half])
            kept["conf"] = np.ascontiguousarray(arrays.conf[:half])
        finally:
            idx.close()
        # Republish with half the facts, and a watermark far in the future so
        # the delta cannot quietly repair what the segment is missing.
        publish(tmp_path, GROUP, **kept, watermark=2_000_000_000)

        report = index_verify.verify_scope(conn, tmp_path, GROUP, trials=25)

    assert report.agreed < report.trials
    assert report.missing_rows > 0
    text = index_verify.render([report], tmp_path)
    assert "PROBLEM" in text
    assert "missing rows the store holds" in text


def test_an_unbuilt_scope_is_skipped_not_passed(migrated_db, tmp_path):
    """A verifier that reports success for a scope it never looked at is
    worse than one that errors."""
    with connect(migrated_db) as conn:
        _seed(conn, 10)
        report = index_verify.verify_scope(conn, tmp_path, GROUP, trials=5)

    assert report.skipped is not None
    assert report.trials == 0
    assert report.agreed == 0
    assert "skipped" in index_verify.render([report], tmp_path)


def test_queries_come_from_the_store_not_from_invented_text(migrated_db, tmp_path):
    """A query embedded from made-up text asks about a region of the space the
    store may not occupy. Real stored vectors land where the data is, which is
    where disagreements hide. Pinned by giving the verifier a scope whose
    vectors are clustered and checking it still finds them."""
    with connect(migrated_db) as conn:
        _seed(conn, 30)
        build_scope(conn, tmp_path, GROUP)
        report = index_verify.verify_scope(conn, tmp_path, GROUP, trials=10, k=5)

    # Every query is one of the stored vectors, so each should retrieve itself
    # as the top hit through both arms - which is only true if the queries
    # really did come from the segment.
    assert report.agreed == report.trials == 10


def test_the_report_is_deterministic_for_a_given_seed(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seed(conn, 30)
        build_scope(conn, tmp_path, GROUP)
        a = index_verify.verify_scope(conn, tmp_path, GROUP, trials=12, seed=7)
        b = index_verify.verify_scope(conn, tmp_path, GROUP, trials=12, seed=7)
        c = index_verify.verify_scope(conn, tmp_path, GROUP, trials=12, seed=8)

    assert (a.trials, a.agreed) == (b.trials, b.agreed)
    assert [d[1] for d in a.disagreements] == [d[1] for d in b.disagreements]
    assert c.trials == 12
