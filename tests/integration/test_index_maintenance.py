"""The index keeps itself current, or it decays into a slower pgvector.

A derived structure nobody rebuilds does not fail, it degrades: every write
widens the delta, every read patches more of its answer in SQL, and nothing
errors. That is the exact defect shape this project keeps finding - a setting
saying a feature is on while the derived data it needs is absent - so these
tests are about the trigger firing and, just as importantly, about it NOT
firing when it should not.
"""

from __future__ import annotations

import time

from hash_embedder import HashEmbedder

from echo_memory.index import maintain
from echo_memory.index.build import build_scope
from echo_memory.index.segment import FILE_MODE
from echo_memory.index.vector import ScopeIndex
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "maint-scope"


def _write(conn, embedder, i, text, *, assume_new=True):
    src, tgt = f"mt-{i}-a", f"mt-{i}-b"
    write_episode(
        conn, GROUP, f"s{i}-{'n' if assume_new else 'r'}",
        [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
        [{"source": src, "target": tgt, "relation_type": "relates_to",
          "confidence": "extracted", "fact": text}],
        {}, embedder, assume_new=assume_new,
    )


def _generation(root) -> int | None:
    idx = ScopeIndex.open(root, GROUP)
    if idx is None:
        return None
    try:
        return idx.manifest.generation
    finally:
        idx.close()


def test_the_rule_is_proportional_not_a_fixed_interval(migrated_db, tmp_path):
    """The lesson bm25.refresh_if_due paid for: a constant interval cannot
    bound a proportional drift, so a scope rebuilt at 500 goes stale at 600
    and is not rebuilt until 1000 - off for four fifths of the writes while
    its setting says it is on."""
    assert maintain.is_stale(100, 11, 0)
    assert not maintain.is_stale(100, 9, 0)
    assert maintain.is_stale(1000, 101, 0)
    assert not maintain.is_stale(1000, 99, 0)


def test_a_retraction_counts_double(migrated_db, tmp_path):
    """An addition costs one extra row scored in SQL. A suppression means the
    segment is actively returning a withdrawn fact, and only the suppression
    query running correctly keeps that from a caller."""
    assert maintain.drift(0, 5) == 10
    assert maintain.is_stale(100, 0, 6)
    assert not maintain.is_stale(100, 0, 3)


def test_a_tiny_scope_does_not_rebuild_on_every_write(migrated_db, tmp_path):
    """Ten percent of a 12-fact scope is one write. Proportion is the wrong
    instrument down there, and rebuilding a 12-row segment per write is pure
    overhead against a scan that costs microseconds either way."""
    assert not maintain.is_stale(12, 2, 0)
    assert not maintain.is_stale(12, 7, 0)
    assert maintain.is_stale(12, 9, 0)


def test_writing_past_the_threshold_rebuilds_the_segment(
    migrated_db, tmp_path, monkeypatch,
):
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(40):
            _write(conn, embedder, i, f"fact {i}")
        build_scope(conn, tmp_path, GROUP)
        assert _generation(tmp_path) == 1

        # Seven writes: drift 7, under MIN_REBUILD_DRIFT of 8, so nothing
        # happens even though 7 is already past 10% of a 40-row scope.
        for i in range(100, 107):
            _write(conn, embedder, i, f"later fact {i}")
        assert _generation(tmp_path) == 1

        # The eighth crosses both bars and rebuilds, from inside the write
        # path. Note the count: the rebuild happens DURING that write, so the
        # segment holds 48 rows, not the 50 a reader of this test might
        # expect. The trigger fires as soon as it is due rather than at some
        # later convenient moment, which is the whole point.
        _write(conn, embedder, 107, "the eighth fact")
        assert _generation(tmp_path) == 2
        idx = ScopeIndex.open(tmp_path, GROUP)
        try:
            assert idx.n == 48
        finally:
            idx.close()

        # And drift is now reset, so the next two writes do not rebuild again.
        for i in range(200, 202):
            _write(conn, embedder, i, f"after the rebuild {i}")
        assert _generation(tmp_path) == 2
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_nothing_happens_when_the_index_is_switched_off(
    migrated_db, tmp_path, monkeypatch,
):
    """Every installation that has not opted in. The check must cost nothing
    and must not create anything."""
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(30):
            _write(conn, embedder, i, f"fact {i}")
        assert maintain.rebuild_if_due(conn, GROUP) is False
    assert list(tmp_path.iterdir()) == []


def test_a_scope_with_no_segment_is_never_built_by_a_write(
    migrated_db, tmp_path, monkeypatch,
):
    """Maintaining what an operator chose is predictable. Deciding on their
    behalf to spend six seconds projecting a large scope during somebody's
    write_episode is not. `index build` is that decision."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(30):
            _write(conn, embedder, i, f"fact {i}")
        assert _generation(tmp_path) is None
        assert maintain.rebuild_if_due(conn, GROUP) is False
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_a_broken_index_root_does_not_fail_the_write(
    migrated_db, tmp_path, monkeypatch,
):
    """The contract that makes this safe on the write path at all: the episode
    is already durable, and no amount of index trouble may make a successful
    write look failed."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(20):
            _write(conn, embedder, i, f"fact {i}")
        build_scope(conn, tmp_path, GROUP)

        def explode(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(maintain, "build_scope", explode)
        for i in range(300, 310):
            _write(conn, embedder, i, f"after the break {i}")

        # Every write landed, despite the rebuild failing on each one.
        live = conn.execute(
            """SELECT count(*) FROM public.fact_embedding WHERE group_id = %s""",
            (GROUP,),
        ).fetchone()[0]
        assert live == 30
        assert _generation(tmp_path) == 1
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_a_rebuild_already_underway_is_not_duplicated(
    migrated_db, tmp_path, monkeypatch,
):
    """Two writers both deciding to rebuild should not both do it. The lock is
    non-blocking here: waiting would add the rebuild's duration to this write
    for no benefit, since the work is already being done."""
    import fcntl
    import os

    from echo_memory.index.vector import scope_dir

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(40):
            _write(conn, embedder, i, f"fact {i}")
        build_scope(conn, tmp_path, GROUP)

        # Drift the scope with the trigger switched off, so the drift is still
        # there when the assertions run. Leaving it on means the write path
        # rebuilds partway through and there is nothing left to race over -
        # which is the feature working, and makes this a test of nothing.
        monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)
        for i in range(400, 410):
            _write(conn, embedder, i, f"drifting {i}")
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")

        # FILE_MODE, not a literal 0o644. This file sits in the directory
        # holding somebody's facts, and a test that creates it world readable
        # both contradicts what the code now does and keeps the CodeQL alert
        # alive on a line nobody would think to look at.
        d = scope_dir(tmp_path, GROUP)
        fd = os.open(d / ".publish.lock", os.O_CREAT | os.O_RDWR, FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            before = _generation(tmp_path)
            assert maintain.rebuild_if_due(conn, GROUP, now=int(time.time())) is False
            assert _generation(tmp_path) == before
        finally:
            os.close(fd)

        # Released, so the next one proceeds.
        assert maintain.rebuild_if_due(conn, GROUP, now=int(time.time())) is True
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)
