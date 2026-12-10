"""An erasure must remove the vectors from the FILE, not only from the table.

`erase()` deletes `fact_embedding` and `node_embedding`, and `vacuum()`
reclaims their pages. `docs/ERASURE.md` says why in as many words: inversion
recovers a meaningful fraction of source text from a MiniLM vector, so the
vectors are as much subject data as the text is.

Echo Index publishes a per-scope segment holding `vectors float32[n, dim]` -
a verbatim copy of those same vectors - and it is on by default. Until this
file existed, `erase()` left it there, so an erasure deleted the database
and not the data.

The bound is worth stating because it decides how alarming this is. The
segment is 0600 inside a 0700 directory, so it was never world-readable, and
the erased fact's TEXT never came back: `_fetch_facts` is scope-filtered and
the `graph_edge` row is gone. What persisted was recoverable embedding bytes,
indefinitely, until something happened to rebuild that scope - which for a
quiet scope is never.

Every erasure test before this one asserted over tables, which is exactly why
none of them could see it. This one asserts over the filesystem.
"""

from __future__ import annotations

import numpy as np
from hash_embedder import HashEmbedder

from echo_index.search import scope_dir
from echo_memory import erasure
from echo_memory.index.build import build_scope
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "erasure-segments"
SECRET = "the quarterly figures were restated after the audit"


def _write(conn, text: str, src: str, tgt: str) -> str:
    out = write_episode(
        conn, GROUP, "s1",
        [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
        [{"source": src, "target": tgt, "relation_type": "relates_to",
          "fact": text, "confidence": "extracted"}],
        {}, HashEmbedder(), assume_new=True,
    )
    assert out.get("edges_created"), out
    return out["edges_created"][0]


def _vectors_on_disk(root, group_id) -> int:
    """How many float32 rows this scope's segment holds, 0 if it has none."""
    d = scope_dir(root, group_id)
    if not d.exists():
        return 0
    total = 0
    for f in d.rglob("*"):
        if f.is_file() and f.stat().st_size > 0:
            total += f.stat().st_size
    return total


def test_the_fixture_really_publishes_a_segment(migrated_db, tmp_path, monkeypatch):
    """If the build wrote nothing, the test below would pass over an absence
    and prove the opposite of what it claims."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        _write(conn, SECRET, "alpha", "beta")
        _write(conn, "an unrelated fact", "gamma", "delta")
        build_scope(conn, tmp_path, GROUP)

    assert scope_dir(tmp_path, GROUP).exists(), "no segment directory was created"
    assert _vectors_on_disk(tmp_path, GROUP) > 0, "the segment is empty"


def test_erasing_a_scope_removes_its_segment(migrated_db, tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        _write(conn, SECRET, "alpha", "beta")
        build_scope(conn, tmp_path, GROUP)
        assert _vectors_on_disk(tmp_path, GROUP) > 0

        plan = erasure.plan(conn, GROUP, scope=True)
        erasure.erase(conn, GROUP, plan, requested_by="ayush", reason="a test")

    assert not scope_dir(tmp_path, GROUP).exists(), (
        "the segment survived an erasure of the whole scope, so a verbatim "
        "copy of every vector is still on disk"
    )


def test_erasing_one_fact_removes_the_segment_too(migrated_db, tmp_path, monkeypatch):
    """A single-fact erasure drops the whole scope's segment rather than
    rewriting it. That is deliberate: a rewrite is one more way to leave a
    row behind, and the next read falls back to SQL while the next build
    regenerates without the erased fact."""
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        edge_id = _write(conn, SECRET, "alpha", "beta")
        _write(conn, "a fact nobody asked to erase", "gamma", "delta")
        build_scope(conn, tmp_path, GROUP)
        assert _vectors_on_disk(tmp_path, GROUP) > 0

        plan = erasure.plan(conn, GROUP, fact=edge_id)
        erasure.erase(conn, GROUP, plan, requested_by="ayush", reason="a test")

        survivors = conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]

    assert survivors == 1, "the fixture erased the wrong number of facts"
    assert not scope_dir(tmp_path, GROUP).exists(), (
        "one fact was erased and the segment holding its vector remained"
    )


def test_dropping_a_segment_that_is_not_there_is_not_an_error(tmp_path, monkeypatch):
    """Dropping a scope with no directory must not raise.

    The database work has already committed by the time `_drop_segments`
    runs, so a raise would report a completed erasure as failed - and an
    operator who reruns it, finds nothing to erase and concludes the data is
    gone is worse off than one who reads a log line.

    Called directly rather than through `erase()`, because reaching this
    state through the write path turns out to be hard: `write_episode` calls
    `index_maintain.rebuild_if_due_quietly`, so a scope that has been written
    to usually HAS a directory before anything asks for a build. That is
    worth knowing on its own - the segment is not created lazily at first
    read - and it is why the two tests above seed through `build_scope`
    rather than assuming an absence.
    """
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    never_written = "a-scope-that-does-not-exist"
    assert not scope_dir(tmp_path, never_written).exists()

    erasure._drop_segments(never_written)  # must not raise

    assert not scope_dir(tmp_path, never_written).exists()


def test_another_scopes_segment_is_untouched(migrated_db, tmp_path, monkeypatch):
    """Erasure is per scope on disk as well as in the database. A scope dir
    is named by sha256(group_id), so this also pins that the right hash is
    being removed rather than the directory simply being emptied."""
    other = "erasure-segments-other"
    monkeypatch.setenv("ECHO_MEMORY_INDEX_ROOT", str(tmp_path))
    with connect(migrated_db) as conn:
        _write(conn, SECRET, "alpha", "beta")
        write_episode(
            conn, other, "s1",
            [{"name": "x", "type": "thing"}, {"name": "y", "type": "thing"}],
            [{"source": "x", "target": "y", "relation_type": "relates_to",
              "fact": "a fact in another tenant", "confidence": "extracted"}],
            {}, HashEmbedder(), assume_new=True,
        )
        build_scope(conn, tmp_path, GROUP)
        build_scope(conn, tmp_path, other)
        theirs = _vectors_on_disk(tmp_path, other)
        assert theirs > 0

        plan = erasure.plan(conn, GROUP, scope=True)
        erasure.erase(conn, GROUP, plan, requested_by="ayush", reason="a test")

    assert not scope_dir(tmp_path, GROUP).exists()
    assert _vectors_on_disk(tmp_path, other) == theirs, (
        "erasing one scope removed another scope's segment"
    )
    _ = np
