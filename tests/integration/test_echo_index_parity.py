"""Echo Index must answer exactly what the shipped SQL path answers.

This is the test that licenses the replacement. Everything else about the new
layer - the format, the atomic swap, the scan ceiling - is machinery; the only
claim a reader of this project should have to take on faith is that swapping
the storage engine did not change the answer, and this file is where that
claim is checked against the engine it replaces rather than against itself.

The SQL arm runs at `relaxed_order` with `ef_search=200`, which is the most
accurate configuration pgvector has. Running the comparison against a weaker
setting would let Echo Index win by being compared to a retriever we already
know loses rows, and a parity test you can pass by lowering the bar on the
other side is not a parity test.

Measured against the author's live store on 2026-12-03, outside this suite:
75 of 75 queries identical across the three real scopes (1082, 512, 499
facts), at 41-43x the speed. These tests pin that agreement on a database the
suite builds, so it keeps holding.
"""

from __future__ import annotations

import numpy as np
from hash_embedder import HashEmbedder

from echo_index.search import ScopeIndex
from echo_memory.index.build import build_scope
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval.query_memory import vector_candidate_sql

GROUP = "parity-scope"
OTHER = "a-different-scope"


def _seed(conn, group: str, n: int, *, offset: int = 0) -> HashEmbedder:
    """`n` facts, each between a fresh pair of entities.

    Distinct entity names per fact, because restatement collapses two writes
    of the same claim into one edge and a test that wrote the same text twice
    would quietly index fewer rows than it asked for.
    """
    embedder = HashEmbedder()
    for i in range(offset, offset + n):
        src, tgt = f"entity-{group}-{i}-a", f"entity-{group}-{i}-b"
        write_episode(
            conn, group, f"session-{i}",
            [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
            [{"source": src, "target": tgt, "relation_type": "relates_to",
              "confidence": "extracted",
              "fact": f"fact number {i} in {group} about {src} and {tgt}"}],
            {}, embedder, assume_new=True,
        )
    return embedder


def _sql_arm(conn, group: str, q: np.ndarray, limit: int, as_of: int | None = None):
    """The shipped query, rendered by the shipped renderer, at pgvector's most
    accurate setting. Ordered the way `_vector_candidates` orders it."""
    conn.execute("SET hnsw.ef_search = 200")
    conn.execute("SET hnsw.iterative_scan = relaxed_order")
    rows = conn.execute(
        vector_candidate_sql(as_of=as_of, only=False),
        [q.tolist(), group, q.tolist(), limit],
    ).fetchall()
    return [r[0] for r in sorted(rows, key=lambda r: (-float(r[1]), r[0]))]


def _queries(embedder, k: int = 20) -> list[np.ndarray]:
    return [
        np.asarray(embedder.embed(f"query probe number {i}"), dtype=np.float32)
        for i in range(k)
    ]


def test_echo_index_agrees_with_the_sql_path(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        embedder = _seed(conn, GROUP, 60)
        build_scope(conn, tmp_path, GROUP)

        with ScopeIndex.open(tmp_path, GROUP) as idx:
            assert idx.n == 60
            for q in _queries(embedder):
                want = _sql_arm(conn, GROUP, q, 10)
                got = [str(h.edge_id) for h in idx.search(q, 10)]
                assert got == want


def test_the_segment_holds_only_its_own_scope(migrated_db, tmp_path):
    """The partition IS the predicate. A segment that leaked another scope's
    rows would be the filtered-ANN bug reintroduced in a new place, and it
    would not show up as slow - it would show up as another tenant's facts in
    a result."""
    with connect(migrated_db) as conn:
        embedder = _seed(conn, GROUP, 20)
        _seed(conn, OTHER, 20, offset=500)
        build_scope(conn, tmp_path, GROUP)

        mine = {
            r[0] for r in conn.execute(
                "SELECT edge_id::text FROM public.fact_embedding WHERE group_id = %s",
                (GROUP,),
            ).fetchall()
        }
        with ScopeIndex.open(tmp_path, GROUP) as idx:
            assert idx.n == 20
            for q in _queries(embedder, 5):
                got = {str(h.edge_id) for h in idx.search(q, 50)}
                assert got <= mine


def test_as_of_agrees_with_the_sql_path_after_a_supersession(migrated_db, tmp_path):
    """Bitemporal parity, which is the half most likely to drift: the segment
    stores T_OPEN where the row stores NULL, so the two predicates are written
    differently even though they have to mean the same thing."""
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(8):
            src, tgt = f"bt-{i}-a", f"bt-{i}-b"
            write_episode(
                conn, GROUP, f"s{i}",
                [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
                [{"source": src, "target": tgt, "relation_type": "relates_to",
                  "confidence": "extracted",
                  "fact": f"the original claim {i} about {src}"}],
                {}, embedder, assume_new=True,
            )
        # Supersede half of them, which is what sets t_invalid on the first
        # write and t_valid on the second.
        for i in range(4):
            src, tgt = f"bt-{i}-a", f"bt-{i}-b"
            write_episode(
                conn, GROUP, f"s{i}-again",
                [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
                [{"source": src, "target": tgt, "relation_type": "relates_to",
                  "confidence": "extracted",
                  "fact": f"the revised claim {i} about {src}"}],
                {}, embedder, assume_new=False,
            )

        build_scope(conn, tmp_path, GROUP)
        with ScopeIndex.open(tmp_path, GROUP) as idx:
            for q in _queries(embedder, 10):
                assert [str(h.edge_id) for h in idx.search(q, 20)] == \
                    _sql_arm(conn, GROUP, q, 20)


def test_a_fact_written_after_the_build_is_absent_and_the_watermark_says_so(
    migrated_db, tmp_path,
):
    """Staleness is a property the caller can see, not a surprise.

    A segment is current as of its watermark. This pins both halves of that
    contract: the new fact really is missing, AND the watermark is old enough
    that a delta query over `(watermark, now]` would find it. The second half
    is the one that matters - a segment that is stale without saying so is
    indistinguishable from one that lost a row.
    """
    with connect(migrated_db) as conn:
        embedder = _seed(conn, GROUP, 10)
        manifest = build_scope(conn, tmp_path, GROUP)

        _seed(conn, GROUP, 1, offset=900)
        after = {
            r[0] for r in conn.execute(
                "SELECT edge_id::text FROM public.fact_embedding WHERE group_id = %s",
                (GROUP,),
            ).fetchall()
        }
        assert len(after) == 11

        with ScopeIndex.open(tmp_path, GROUP) as idx:
            assert idx.n == 10
            seen = set()
            for q in _queries(embedder, 5):
                seen |= {str(h.edge_id) for h in idx.search(q, 50)}
            missing = after - seen
            assert len(missing) == 1

            newest = conn.execute(
                """SELECT max((f.properties ->> '"t_valid"'::agtype)::bigint)
                     FROM public.fact_embedding fe
                     JOIN echo_memory."FACT" f ON f.id = fe.edge_id::text::graphid
                    WHERE fe.group_id = %s""",
                (GROUP,),
            ).fetchone()[0]
            assert newest > manifest.watermark


def test_rebuilding_picks_up_the_new_fact(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 10)
        first = build_scope(conn, tmp_path, GROUP)
        _seed(conn, GROUP, 1, offset=900)
        second = build_scope(conn, tmp_path, GROUP)

        assert (first.n, second.n) == (10, 11)
        assert second.generation == first.generation + 1
        with ScopeIndex.open(tmp_path, GROUP) as idx:
            assert idx.n == 11


def test_vectors_land_unit_normed_so_scores_are_cosine(migrated_db, tmp_path):
    """`search` reports its score as cosine similarity, and a caller is told
    that number means the same thing from one query to the next. That is only
    true if the stored rows are unit length."""
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 15)
        build_scope(conn, tmp_path, GROUP)
        with ScopeIndex.open(tmp_path, GROUP) as idx:
            block = idx.vectors
            norms = np.linalg.norm(block, axis=1)
            np.testing.assert_allclose(norms, 1.0, atol=1e-5)
