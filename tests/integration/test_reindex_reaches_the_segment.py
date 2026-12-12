"""Re-embedding every fact must reach the copy of those vectors in a segment.

`echo-memory reindex` exists because the embedding text changed and a fact
written before that carries a vector of the fact alone; its own docstring
says mixed vectors "quietly rank worse". `echo-memory embedding` exists to
change the model outright.

Both UPDATE `fact_embedding.embedding` in place. Neither moves `t_valid` or
`t_invalid`, and those are the only two columns the segment's staleness delta
looks at:

    additions     t_valid   > watermark
    suppressions  t_invalid > watermark
    drift         additions + 2 * suppressions

So a re-embed produces drift 0, `is_stale` is False, the segment is never
rebuilt, and Echo Index keeps answering out of the vectors the operator just
replaced. The command reports every fact updated and the thing that reads
them does not see one of them.

This was latent while the index was off by default. 0.7.0 turned it on, which
is what made it reachable by anybody who has a segment.
"""

from __future__ import annotations

import time

import numpy as np
from hash_embedder import HashEmbedder

from echo_index.search import ScopeIndex
from echo_memory.index import maintain
from echo_memory.index.build import build_scope
from echo_memory.index.reader import delta_size
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "reindex-segment-scope"


class ShiftedEmbedder:
    """HashEmbedder's vectors, rotated. Stands in for a different model.

    `reindex` and `embedding` both exist because the vectors a store holds can
    stop being the ones its current settings would produce - a changed
    embedding text in one case, a changed model in the other. Either way the
    table's vectors move and the fact rows do not, which is the whole point.
    """

    dimension = 384

    def __init__(self):
        self._inner = HashEmbedder()

    def embed(self, text: str) -> list[float]:
        v = self._inner.embed(text)
        return v[7:] + v[:7]

    def embed_many(self, texts):
        return [self.embed(t) for t in texts]


def _write(conn, embedder, i):
    src, tgt = f"rs-{i}-a", f"rs-{i}-b"
    write_episode(
        conn, GROUP, f"rs{i}",
        [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
        [{"source": src, "target": tgt, "relation_type": "relates_to",
          "confidence": "extracted", "fact": f"fact number {i} about things"}],
        {}, embedder, assume_new=True,
    )


def _segment_vectors(root) -> dict[int, np.ndarray]:
    """Every vector the segment holds, by edge id."""
    idx = ScopeIndex.open(root, GROUP)
    assert idx is not None, "the scope has no segment; the test built one"
    try:
        return {
            int(eid): np.array(idx.vectors[row], dtype=np.float32, copy=True)
            for row, eid in enumerate(idx.edge_ids)
        }
    finally:
        idx.close()


def _table_vectors(conn) -> dict[int, np.ndarray]:
    rows = conn.execute(
        "SELECT edge_id, embedding FROM public.fact_embedding "
        "WHERE group_id = %s",
        (GROUP,),
    ).fetchall()
    return {
        int(eid): np.array(
            vec.to_list() if hasattr(vec, "to_list") else list(vec),
            dtype=np.float32,
        )
        for eid, vec in rows
    }


def test_a_reindex_leaves_the_segment_holding_the_old_vectors(
    migrated_db, tmp_path, monkeypatch
):
    """The defect, stated as the thing a user would observe.

    An operator runs `reindex`, it reports every fact updated, and every read
    that goes through Echo Index still ranks on the vectors from before.
    """
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path / "index"))
    with connect(migrated_db) as conn:
        _body(conn, tmp_path)


def _body(conn, tmp_path):
    embedder = HashEmbedder()
    for i in range(12):
        _write(conn, embedder, i)

    root = tmp_path / "index"
    build_scope(conn, root, GROUP)
    built = _segment_vectors(root)
    assert len(built) == 12, built.keys()

    # Re-embed with a DIFFERENT model. Every vector in the table changes.
    from echo_memory.cli.reindex import reindex
    result = reindex(conn, [GROUP], ShiftedEmbedder())
    assert result["updated"] == 12, result

    table = _table_vectors(conn)
    changed = [e for e in table if not np.allclose(table[e], built[e])]
    assert len(changed) == 12, (
        "the fixture is vacuous: reindex did not actually change the vectors"
    )

    # The staleness signal cannot see it.
    additions, suppressions = delta_size(conn, root, GROUP, now=int(time.time()))
    assert (additions, suppressions) == (0, 0), (additions, suppressions)
    assert not maintain.is_stale(len(table), additions, suppressions)

    # ...so reindex must rebuild the segment itself rather than wait to be
    # told. Assert the OBSERVABLE state before the mechanism that produces
    # it: a test whose first failure is a KeyError on a new result field
    # proves an API changed, not that the defect is real.
    still = _segment_vectors(root)
    stale = [e for e in still if np.allclose(still[e], built[e])]
    assert stale == [], (
        f"{len(stale)} of {len(still)} vectors in the segment are the ones "
        "reindex replaced. Echo Index is on by default, so every read of this "
        "scope ranks on vectors the operator believes are gone."
    )

    # And it holds the NEW ones, which is the half an assertion about absence
    # cannot establish on its own.
    for edge_id, vec in still.items():
        assert np.allclose(vec, table[edge_id], atol=1e-6), edge_id

    # Only now the mechanism, so the report and the reality cannot diverge.
    assert result["segments"] == [GROUP], result["segments"]


def test_the_drift_counters_still_cannot_see_a_reembed(
    migrated_db, tmp_path, monkeypatch
):
    """The reason the fix is a rebuild rather than a better threshold.

    If this ever starts failing, `delta_size` has learned to see a vector
    change, and `rebuild_after_reembed` can become conditional. Until then an
    unconditional rebuild is the only correct answer, and this records why.
    """
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path / "index"))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(12):
            _write(conn, embedder, i)
        root = tmp_path / "index"
        build_scope(conn, root, GROUP)

        from echo_memory.cli.reindex import reindex
        reindex(conn, [GROUP], ShiftedEmbedder())

        adds, sups = delta_size(conn, root, GROUP, now=int(time.time()))
        assert (adds, sups) == (0, 0)
        assert not maintain.is_stale(12, adds, sups)
