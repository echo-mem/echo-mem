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

from echo_index.format import FILE_MODE
from echo_index.search import ScopeIndex
from echo_memory.index import maintain
from echo_memory.index.build import build_scope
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
        # The first segment arrives from the write path now, so force a known
        # baseline rather than depending on which write crossed the bar.
        gen0 = build_scope(conn, tmp_path, GROUP).generation

        # Seven writes: drift 7, under MIN_REBUILD_DRIFT of 8, so nothing
        # happens even though 7 is already past 10% of a 40-row scope.
        for i in range(100, 107):
            _write(conn, embedder, i, f"later fact {i}")
        assert _generation(tmp_path) == gen0

        # The eighth crosses both bars and rebuilds, from inside the write
        # path. Note the count: the rebuild happens DURING that write, so the
        # segment holds 48 rows, not the 50 a reader of this test might
        # expect. The trigger fires as soon as it is due rather than at some
        # later convenient moment, which is the whole point.
        _write(conn, embedder, 107, "the eighth fact")
        assert _generation(tmp_path) == gen0 + 1
        idx = ScopeIndex.open(tmp_path, GROUP)
        try:
            assert idx.n == 48
        finally:
            idx.close()

        # And drift is now reset, so the next two writes do not rebuild again.
        for i in range(200, 202):
            _write(conn, embedder, i, f"after the rebuild {i}")
        assert _generation(tmp_path) == gen0 + 1
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_nothing_happens_when_the_index_is_switched_off(
    migrated_db, tmp_path, monkeypatch,
):
    """Switched off is a complete fallback, not a degraded mode: nothing is
    consulted and nothing is created."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(30):
            _write(conn, embedder, i, f"fact {i}")
        assert maintain.rebuild_if_due(conn, GROUP) is False
    assert list(tmp_path.iterdir()) == []


def test_a_small_scope_gets_its_first_segment_from_a_write(
    migrated_db, tmp_path, monkeypatch,
):
    """"Run `echo-memory index build`" is a step nobody takes, so a store that
    needed it would simply never get an index. Below AUTO_BUILD_MAX the
    projection is about a quarter of a second, once per scope ever, and the
    write path does it."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        _write(conn, embedder, 0, "the first fact")
        # The very first write builds it, when the scope holds one row.
        assert _generation(tmp_path) == 1

        for i in range(1, 12):
            _write(conn, embedder, i, f"fact {i}")
        # Later writes drift past the bar and rebuild, so the generation has
        # moved on. The segment itself lags by up to the drift threshold and
        # that is the design, not a fault - so the thing to assert is what a
        # READ returns, which is the segment plus the delta.
        assert _generation(tmp_path) >= 1
        idx = ScopeIndex.open(tmp_path, GROUP)
        try:
            assert 1 <= idx.n <= 12
        finally:
            idx.close()

        import time as _time

        import numpy as _np

        from echo_memory.index.reader import scoped_search

        seen: set[int] = set()
        now = int(_time.time()) + 1
        for i in range(20):
            q = _np.asarray(embedder.embed(f"probe {i}"), dtype=_np.float32)
            hits = scoped_search(conn, tmp_path, GROUP, q, 50, now=now)
            assert hits is not None
            seen |= {h.edge_id for h in hits}
        live = {
            int(r[0]) for r in conn.execute(
                "SELECT edge_id::text::bigint FROM public.fact_embedding "
                "WHERE group_id = %s", (GROUP,),
            ).fetchall()
        }
        assert len(live) == 12
        assert seen == live, "a read must return the whole scope, segment lag or not"
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_a_large_scope_is_left_for_an_operator(
    migrated_db, tmp_path, monkeypatch,
):
    """Above the bar it stays a decision. Spending six seconds projecting a
    132,000-row scope inside somebody's write_episode is not a trade to make
    on their behalf, and `index status` lists every scope still waiting."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        # Grow the scope with the index off, so it is already over the bar the
        # first time anything looks at it. Writing up through the threshold
        # with it on would have the early writes build it legitimately, which
        # is the behaviour the previous test pins.
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
        embedder = HashEmbedder()
        for i in range(12):
            _write(conn, embedder, i, f"fact {i}")
        assert _generation(tmp_path) is None

        monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
        monkeypatch.setattr(maintain, "AUTO_BUILD_MAX", 5)
        assert maintain.rebuild_if_due(conn, GROUP) is False
        assert _generation(tmp_path) is None

        # And it is only the size that holds it back.
        monkeypatch.setattr(maintain, "AUTO_BUILD_MAX", 5000)
        assert maintain.rebuild_if_due(conn, GROUP) is True
        assert _generation(tmp_path) == 1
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
        gen_before = _generation(tmp_path)
        for i in range(300, 310):
            _write(conn, embedder, i, f"after the break {i}")

        # Every write landed, despite the rebuild failing on each one.
        live = conn.execute(
            """SELECT count(*) FROM public.fact_embedding WHERE group_id = %s""",
            (GROUP,),
        ).fetchone()[0]
        assert live == 30
        assert _generation(tmp_path) == gen_before
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_a_rebuild_already_underway_is_not_duplicated(
    migrated_db, tmp_path, monkeypatch,
):
    """Two writers both deciding to rebuild should not both do it. The lock is
    non-blocking here: waiting would add the rebuild's duration to this write
    for no benefit, since the work is already being done."""
    import fcntl
    import os

    from echo_index.search import scope_dir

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
        monkeypatch.setenv("ECHO_MEMORY_INDEX", "0")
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


# A segment discarded because it was known to be wrong.
#
# `write_episode` discards a scope's segment when it shortens the valid
# window of an already retired fact, which the delta cannot see. A small scope
# is rebuilt in the same call. A large one is not, on purpose - see
# AUTO_BUILD_MAX - and then the scope is on the SQL path until an operator
# rebuilds it. Review asked what tells the operator.

WHEN = int(time.time()) - 30 * 86400


def _employ(conn, employer, day, session):
    result = write_episode(
        conn, GROUP, session,
        [{"name": "Alice", "type": "person"}, {"name": employer, "type": "company"}],
        [{"source": "Alice", "target": employer, "relation_type": "employed_by",
          "confidence": "extracted", "fact": f"Alice works at {employer}",
          "valid_from": WHEN + day * 86400}],
        None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )
    assert result["stored"], result


def _history_with_a_segment(conn, root):
    """Globex from day 3, Acme from day 1 stored closed, then a segment."""
    from echo_memory.graph import cardinality

    cardinality.declare(conn, GROUP, "employed_by", "single", "test")
    _employ(conn, "Globex", 3, "s1")
    _employ(conn, "Acme", 1, "s2")
    build_scope(conn, root, GROUP)
    assert _generation(root) is not None, "precondition: there is a segment"


def test_a_discarded_segment_is_logged_as_a_warning(
    migrated_db, tmp_path, monkeypatch, caplog,
):
    """At info it is invisible in every deployment that logs warnings and
    above, and it is the only record that a scope lost its index."""
    import logging

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    # Attached directly: the package logger does not always propagate.
    maintain._logger.addHandler(caplog.handler)
    try:
        with connect(migrated_db) as conn:
            _history_with_a_segment(conn, tmp_path)
            caplog.clear()

            _employ(conn, "Initech", 2, "s3")
    finally:
        maintain._logger.removeHandler(caplog.handler)

    discarded = [r for r in caplog.records if r.getMessage() == "index_discarded"]
    assert discarded, "discarding a segment logged nothing"
    assert {r.levelno for r in discarded} == {logging.WARNING}
    assert discarded[0].group_id == GROUP
    assert discarded[0].otherwise == "echo-memory index build"


def test_a_small_scope_is_rebuilt_in_the_same_write(
    migrated_db, tmp_path, monkeypatch,
):
    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        _history_with_a_segment(conn, tmp_path)

        _employ(conn, "Initech", 2, "s3")

        idx = ScopeIndex.open(tmp_path, GROUP)
        assert idx is not None, "a small scope was left without a segment"
        try:
            assert idx.n == 3, "the rebuilt segment does not hold the new fact"
        finally:
            idx.close()


def test_a_scope_too_large_to_rebuild_shows_in_index_status(
    migrated_db, tmp_path, monkeypatch,
):
    """Above AUTO_BUILD_MAX nothing rebuilds, so the scope has no segment
    and reads take the SQL path. `index status` has to say so, and count it,
    or the warning above is the only trace and it is in a log."""
    from echo_memory.cli import index_cmd

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    # Every scope is "too large", which is the condition without the rows.
    monkeypatch.setattr(maintain, "AUTO_BUILD_MAX", 0)
    with connect(migrated_db) as conn:
        _history_with_a_segment(conn, tmp_path)
        (before,) = index_cmd.status(conn, tmp_path)
        assert not before.missing and not before.stale, "precondition"

        _employ(conn, "Initech", 2, "s3")

        assert _generation(tmp_path) is None, "it was rebuilt despite the ceiling"
        (after,) = index_cmd.status(conn, tmp_path)
        assert after.missing and after.stale
        rendered = index_cmd.render_status([after], tmp_path)
        assert "not built" in rendered
        assert "1 needing a rebuild" in rendered

        # And the remedy the warning names is the one that works.
        index_cmd.build(conn, tmp_path, [GROUP])
        (rebuilt,) = index_cmd.status(conn, tmp_path)
        assert not rebuilt.missing and rebuilt.rows == 3
