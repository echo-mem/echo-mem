"""Changing the embedding width against a real store.

The unit tests cover the registry. This covers the thing that cannot be
reasoned about: whether PostgreSQL and pgvector accept the sequence the
command performs, in the order it performs it, on a store that already holds
facts, nodes and a retired fact.

No model is downloaded. `set_model` takes the embedder as an argument
precisely so the width under test can be produced by arithmetic.
"""

from __future__ import annotations

import hashlib
import math

import pytest

from echo_memory.cli import embedding_cmd
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "memory:widths"

#: A 768-dimension model from the registry. The name matters because
#: `set_model` reads the target width out of the registry rather than off the
#: embedder, so a test that lied here would pass while the real command failed.
WIDER = "BAAI/bge-base-en-v1.5"


class SizedHashEmbedder:
    """`HashEmbedder`, with the width as a constructor argument.

    Same construction and the same warning it carries: every dimension comes
    from the text, because a version that mixed in the position made distinct
    names come out near-parallel.
    """

    def __init__(self, dimension: int):
        self.dimension = dimension

    def embed(self, text: str) -> list[float]:
        raw: list[float] = []
        block = 0
        while len(raw) < self.dimension:
            digest = hashlib.sha256(f"{block}:{text}".encode()).digest()
            raw.extend(b - 127.5 for b in digest)
            block += 1
        raw = raw[: self.dimension]
        norm = math.sqrt(sum(x * x for x in raw)) or 1.0
        return [x / norm for x in raw]

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


def _seed(conn, embedder):
    write_episode(
        conn,
        group_id=GROUP,
        session_id="widths-1",
        entities=[
            {"name": "pgvector", "type": "tool"},
            {"name": "embedding width", "type": "concept"},
            {"name": "HNSW index", "type": "concept"},
        ],
        facts=[
            {
                "source": "pgvector",
                "target": "embedding width",
                "relation_type": "declares",
                "fact": "the declared dimension lives in atttypmod",
                "confidence": "extracted",
            },
            {
                "source": "pgvector",
                "target": "HNSW index",
                "relation_type": "provides",
                "fact": "an HNSW index is built over a vector column",
                "confidence": "extracted",
            },
        ],
        resolutions=None,
        embedder=embedder,
        assume_new=True,
    )


@pytest.mark.parametrize("target_dim", [768])
def test_set_model_widens_both_columns_and_refills_them(migrated_db, target_dim):
    conn = connect(migrated_db)
    _seed(conn, SizedHashEmbedder(384))

    before = embedding_cmd.status(conn)
    assert before["widths"]["public.fact_embedding"] == 384
    assert before["widths"]["public.node_embedding"] == 384
    assert before["stored"]["model"] == "all-MiniLM-L6-v2"
    assert before["facts"] == 2
    assert before["nodes"] == 3

    result = embedding_cmd.set_model(conn, SizedHashEmbedder(target_dim), WIDER)

    assert result["facts"] == 2
    assert result["nodes"] == 3

    after = embedding_cmd.status(conn)
    assert after["widths"]["public.fact_embedding"] == target_dim
    assert after["widths"]["public.node_embedding"] == target_dim
    assert after["stored"]["model"] == WIDER
    # Every row still has a vector, and it is the new width. A command that
    # widened the column and left the rows empty would pass a width check.
    assert after["facts"] == 2
    assert after["nodes"] == 3
    widths = conn.execute(
        "SELECT DISTINCT vector_dims(embedding) FROM public.fact_embedding"
    ).fetchall()
    assert [w[0] for w in widths] == [target_dim]


def test_the_hnsw_indexes_come_back(migrated_db):
    """They are dropped to let the column change and rebuilt afterwards.

    Without the rebuild the store keeps working and every vector query turns
    into a sequential scan, which is a performance cliff that no test
    asserting results would ever see.
    """
    conn = connect(migrated_db)
    _seed(conn, SizedHashEmbedder(384))
    embedding_cmd.set_model(conn, SizedHashEmbedder(768), WIDER)

    names = {
        row[0]
        for row in conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
            "AND indexname LIKE '%hnsw%'"
        ).fetchall()
    }
    assert names == {"fact_embedding_hnsw_idx", "node_embedding_hnsw_idx"}


def test_writes_work_at_the_new_width(migrated_db):
    """The point of the whole command: a store that now accepts the new model."""
    conn = connect(migrated_db)
    _seed(conn, SizedHashEmbedder(384))
    embedding_cmd.set_model(conn, SizedHashEmbedder(768), WIDER)

    wide = SizedHashEmbedder(768)
    result = write_episode(
        conn,
        group_id=GROUP,
        session_id="widths-2",
        entities=[{"name": "atttypmod", "type": "concept"}],
        facts=[
            {
                "source": "atttypmod",
                "target": "atttypmod",
                "relation_type": "is",
                "fact": "a column's own declaration of its dimension",
                "confidence": "extracted",
            }
        ],
        resolutions=None,
        embedder=wide,
        assume_new=True,
    )
    assert result["stored"] is True

    row = conn.execute(
        "SELECT DISTINCT vector_dims(embedding) FROM public.node_embedding"
    ).fetchall()
    assert [r[0] for r in row] == [768]


def test_a_failed_change_leaves_the_store_at_the_old_width(migrated_db):
    """The transaction is the guarantee, so it gets an assertion.

    A store holding some vectors from one model and some from another does not
    error; it ranks worse than either, invisibly. The only defence is that a
    change either completes or did not happen.
    """
    conn = connect(migrated_db)
    _seed(conn, SizedHashEmbedder(384))

    class FailsHalfway(SizedHashEmbedder):
        def __init__(self):
            super().__init__(768)
            self.calls = 0

        def embed_many(self, texts):
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("model died mid-run")
            return super().embed_many(texts)

    with pytest.raises(RuntimeError):
        embedding_cmd.set_model(conn, FailsHalfway(), WIDER)

    after = embedding_cmd.status(conn)
    assert after["widths"]["public.fact_embedding"] == 384
    assert after["stored"]["model"] == "all-MiniLM-L6-v2"
    assert after["facts"] == 2
