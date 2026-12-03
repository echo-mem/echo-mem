"""`echo-memory index`, the operational surface of a derived index.

The thing worth testing here is not that the commands run. It is that
`status` reports a number an operator can act on, and that `build --stale`
does nothing when nothing needs doing - because that is what makes it safe to
put on a timer, and a "rebuild everything hourly" job on a store with real
scopes is how a 2 vCPU box starts thrashing.
"""

from __future__ import annotations

import time

from hash_embedder import HashEmbedder

from echo_memory.cli import index_cmd
from echo_memory.index.build import build_scope
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "cli-scope"
OTHER = "cli-other"


def _seed(conn, group: str, n: int, *, offset: int = 0) -> HashEmbedder:
    embedder = HashEmbedder()
    for i in range(offset, offset + n):
        src, tgt = f"cli-{group}-{i}-a", f"cli-{group}-{i}-b"
        write_episode(
            conn, group, f"s{i}",
            [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
            [{"source": src, "target": tgt, "relation_type": "relates_to",
              "confidence": "extracted", "fact": f"cli fact {i} about {src}"}],
            {}, embedder, assume_new=True,
        )
    return embedder


def test_status_lists_an_unbuilt_scope_as_needing_a_build(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 12)
        rows = index_cmd.status(conn, tmp_path)

    assert len(rows) == 1
    row = rows[0]
    assert row.group_id == GROUP
    assert row.rows == 12
    assert row.missing and row.stale
    assert row.generation is None

    text = index_cmd.render_status(rows, tmp_path)
    assert "not built" in text
    assert "1 needing a rebuild" in text


def test_a_freshly_built_scope_is_not_stale(migrated_db, tmp_path):
    """The case that decides whether this is safe on a timer. The watermark is
    deliberately backdated by WATERMARK_LAG, so a naive drift count would
    report a just-built scope as stale and the timer would rebuild it forever.
    """
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 20)
        build_scope(conn, tmp_path, GROUP)
        rows = index_cmd.status(conn, tmp_path)

    assert [r.stale for r in rows] == [False]
    assert rows[0].generation == 1
    assert rows[0].bytes_on_disk > 0
    assert "0 needing a rebuild" in index_cmd.render_status(rows, tmp_path)


def test_build_stale_does_nothing_when_nothing_drifted(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 20)
        build_scope(conn, tmp_path, GROUP)
        assert index_cmd.build(conn, tmp_path, only_stale=True) == []
    assert "nothing to build" in index_cmd.render_build([])


def test_enough_drift_marks_a_scope_stale_and_build_stale_picks_it_up(
    migrated_db, tmp_path,
):
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 20)
        build_scope(conn, tmp_path, GROUP)
        # Nine, not six. Drift has to clear BOTH bars: 10% of a 20-row scope
        # is 2, but MIN_REBUILD_DRIFT is 8, because proportion is the wrong
        # instrument on a scope small enough that a scan costs microseconds
        # either way.
        _seed(conn, GROUP, 9, offset=900)

        rows = index_cmd.status(conn, tmp_path)
        assert rows[0].additions == 9
        assert rows[0].stale

        built = index_cmd.build(conn, tmp_path, only_stale=True)
        assert [g for g, _, _ in built] == [GROUP]
        assert [n for _, n, _ in built] == [29]

        assert [r.stale for r in index_cmd.status(conn, tmp_path)] == [False]


def test_a_retraction_counts_double_towards_staleness(migrated_db, tmp_path):
    """A suppression is worse than an addition. An addition costs one extra
    row scored in SQL; a suppression means the segment is actively returning
    something retracted, and only the delta query standing up every time keeps
    that from reaching a caller."""
    with connect(migrated_db) as conn:
        embedder = _seed(conn, GROUP, 40)
        build_scope(conn, tmp_path, GROUP)

        for i in range(3):
            src, tgt = f"cli-{GROUP}-{i}-a", f"cli-{GROUP}-{i}-b"
            write_episode(
                conn, GROUP, f"s{i}-rev",
                [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
                [{"source": src, "target": tgt, "relation_type": "relates_to",
                  "confidence": "extracted", "fact": f"revised {i} about {src}"}],
                {}, embedder, assume_new=False,
            )

        row = index_cmd.status(conn, tmp_path)[0]
        assert (row.additions, row.suppressions) == (3, 3)
        # 3 + 2*3 = 9, over the 4-row bar for a 40-row scope.
        assert row.stale


def test_build_names_only_the_scopes_asked_for(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 8)
        _seed(conn, OTHER, 5, offset=500)
        built = index_cmd.build(conn, tmp_path, [GROUP])

    assert [g for g, _, _ in built] == [GROUP]
    assert index_cmd.status.__name__  # keep the import honest
    with connect(migrated_db) as conn:
        by_scope = {r.group_id: r for r in index_cmd.status(conn, tmp_path)}
    assert by_scope[GROUP].generation == 1
    assert by_scope[OTHER].missing


def test_prune_keeps_the_live_segment(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 6)
        for _ in range(4):
            build_scope(conn, tmp_path, GROUP)
        removed = index_cmd.prune(tmp_path, [GROUP], keep=0)
        assert len(removed) == 3
        rows = index_cmd.status(conn, tmp_path)
    assert rows[0].generation == 4
    assert rows[0].rows == 6


def test_status_says_so_when_reads_are_not_using_the_index(
    migrated_db, tmp_path, monkeypatch,
):
    """Segments built with the flag off are verifiable but inert, which is the
    intended way to check a build before trusting it. An operator looking at a
    healthy status page has to be able to tell those two states apart."""
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 5)
        build_scope(conn, tmp_path, GROUP)
        rows = index_cmd.status(conn, tmp_path)

    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)
    assert "reads are NOT using this index" in index_cmd.render_status(rows, tmp_path)

    monkeypatch.setenv("ECHO_MEMORY_INDEX", "1")
    assert "reads are NOT using this index" not in index_cmd.render_status(
        rows, tmp_path
    )
    monkeypatch.delenv("ECHO_MEMORY_INDEX", raising=False)


def test_status_over_an_empty_store_is_not_an_error(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        rows = index_cmd.status(conn, tmp_path, now=int(time.time()))
    assert rows == []
    assert "no scopes hold embeddings yet" in index_cmd.render_status(rows, tmp_path)
