"""A failed rebuild must not take the segment with it.

`rebuild_after_reembed` discards a scope's directory and projects again when
`publish` refuses a width change. The first version caught `EchoIndexError`
to decide that - and `index/errors.py` makes `EchoIndexError` an alias of
`StoreError`, the BASE of everything this layer raises, `BuildError`
included. So ANY build failure was read as a dimension change and answered
with `shutil.rmtree`.

It was reachable by the ordinary path. `echo-memory embedding set` NULLs
every vector, refills only ACTIVE facts, and deliberately leaves retired
ones NULL (`cli/embedding_cmd.py` says the column cannot return to NOT NULL
while one exists). The build hit the first retired fact, raised
`BuildError`, this clause deleted the scope directory, rebuilt, raised again
- uncaught this time - and left no segment, no CSR and a traceback, after
the transaction had committed.

One superseded fact is enough, which is any store that has used supersession
at all.
"""

from __future__ import annotations

import pytest
from hash_embedder import HashEmbedder

from echo_index.search import ScopeIndex
from echo_memory.index import maintain
from echo_memory.index.build import build_scope
from echo_memory.index.errors import EchoIndexError
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "reembed-destructive"


def _write(conn, embedder, i, *, src=None, tgt=None):
    a = src or f"rd-{i}-a"
    b = tgt or f"rd-{i}-b"
    write_episode(
        conn, GROUP, f"rd{i}",
        [{"name": a, "type": "thing"}, {"name": b, "type": "thing"}],
        [{"source": a, "target": b, "relation_type": "relates_to",
          "confidence": "extracted", "fact": f"fact {i} about things"}],
        {}, embedder, assume_new=True,
    )


def test_build_error_is_not_mistaken_for_a_dimension_change(
    migrated_db, tmp_path, monkeypatch
):
    """The defect: any failure deleted the scope.

    Forced with a stubbed `build_scope` so the test is about the except
    clause rather than about reproducing NULL vectors, which the test below
    does separately.
    """
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path / "index"))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(6):
            _write(conn, embedder, i)
        root = tmp_path / "index"
        build_scope(conn, root, GROUP)
        assert ScopeIndex.open(root, GROUP) is not None

        from echo_memory.index import maintain as m

        def boom(*a, **k):
            raise EchoIndexError("something else went wrong entirely")

        monkeypatch.setattr(m, "build_scope", boom)

        with pytest.raises(EchoIndexError):
            m.rebuild_after_reembed(conn, [GROUP])

        idx = ScopeIndex.open(root, GROUP)
        assert idx is not None, (
            "the segment was deleted by a failure that was not a dimension "
            "change; the operator is left with no index and a traceback"
        )
        idx.close()


def test_a_dimension_change_is_still_recognised():
    """The control, and the pin for the message match.

    `_is_dimension_change` reads the text because `publish` raises the base
    `StoreError` for this. If the wording in `echo_index/search.py` moves,
    this fails - which is the point: the predicate going stale must be loud,
    and its failure mode is a command that stops rather than one that
    deletes.
    """
    real = EchoIndexError(
        "scope 'x' is 384-dimensional and this generation is 768. Changing "
        "dimension means re-embedding the scope, which is a rebuild of "
        "everything rather than a new generation of the same thing."
    )
    assert maintain._is_dimension_change(real)
    assert not maintain._is_dimension_change(EchoIndexError("disk full"))
    assert not maintain._is_dimension_change(
        EchoIndexError("embedding is NULL; the column is NOT NULL")
    )


def test_a_retired_fact_with_no_vector_does_not_break_a_build(
    migrated_db, tmp_path, monkeypatch
):
    """The trigger, reproduced rather than stubbed.

    `embedding set` leaves retired facts NULL on purpose. A build that dies
    on the first one cannot project any scope of a store that has ever
    superseded a fact.
    """
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path / "index"))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(5):
            _write(conn, embedder, i)

        # Supersede one, then blank its vector the way `embedding set` does.
        row = conn.execute(
            "SELECT edge_id FROM public.graph_edge "
            "WHERE group_id = %s ORDER BY edge_id LIMIT 1",
            (GROUP,),
        ).fetchone()
        edge_id = int(row[0])
        conn.execute(
            "UPDATE public.graph_edge SET t_invalid = 1 WHERE edge_id = %s",
            (edge_id,),
        )
        conn.execute(
            "ALTER TABLE public.fact_embedding ALTER COLUMN embedding DROP NOT NULL"
        )
        conn.execute(
            "UPDATE public.fact_embedding SET embedding = NULL WHERE edge_id = %s",
            (edge_id,),
        )

        manifest = build_scope(conn, tmp_path / "index", GROUP)
        assert manifest.n == 4, (
            f"expected the 4 facts that still have vectors, got {manifest.n}"
        )
