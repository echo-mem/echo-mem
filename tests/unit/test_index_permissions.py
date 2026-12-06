"""Nothing this package writes may be readable by another account.

A segment is a verbatim projection of somebody's facts: their vectors, their
edge ids, when each was valid. The whole proposition of the self-hosted
edition is that memory stays on your machine, and "on your machine and legible
to every account on it" is not the same promise.

It was the second one. A 785 KB `seg-000001.eix` landed as `-rw-r--r--`,
because `open()` creates at 0o666 and defers to the umask, and the umask is
not this package's to assume.

CodeQL found the lock files and not the segments, which is the right lesson
about what a static scan can see: the lock files carry a literal mode in the
source, the segments inherit one at runtime. So this test asserts the mode of
every artefact on disk after a real publish, rather than grepping for a
constant.
"""

from __future__ import annotations

import stat

import numpy as np
import pytest

from echo_graph import HINT_NONE, publish_graph
from echo_index.format import DIR_MODE, FILE_MODE, T_OPEN
from echo_index.search import collect, publish, scope_dir

DIM = 8
GROUP = "user:ayush:shared"


def _scope(rng, n):
    v = rng.standard_normal((n, DIM)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return {
        "vectors": np.ascontiguousarray(v),
        "edge_ids": np.arange(n, dtype=np.int64),
        "t_valid": np.zeros(n, dtype=np.int64),
        "t_invalid": np.full(n, T_OPEN, dtype=np.int64),
        "conf": np.ones(n, dtype=np.float32),
    }


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_every_file_a_publish_leaves_is_owner_only(tmp_path):
    rng = np.random.default_rng(1)
    publish(tmp_path, GROUP, **_scope(rng, 20))

    seen = []
    for path in sorted(scope_dir(tmp_path, GROUP).iterdir()):
        seen.append(path.name)
        assert _mode(path) == FILE_MODE, (
            f"{path.name} is {oct(_mode(path))}, expected {oct(FILE_MODE)}. "
            "This file carries somebody's facts or sits beside them."
        )
    # The assertion above is vacuous over an empty directory, and a publish
    # that wrote nothing would pass it.
    assert any(n.endswith(".eix") for n in seen), seen
    assert "manifest.json" in seen, seen


def test_the_scope_directory_is_owner_only(tmp_path):
    rng = np.random.default_rng(2)
    publish(tmp_path, GROUP, **_scope(rng, 5))
    assert _mode(scope_dir(tmp_path, GROUP)) == DIR_MODE


def test_a_directory_that_already_existed_is_tightened(tmp_path):
    """`mkdir(mode=...)` does nothing to a directory that already exists, so a
    store created before this change would keep 0o755 forever. The chmod is
    the half that fixes a deployed index rather than only a new one."""
    d = scope_dir(tmp_path, GROUP)
    d.mkdir(parents=True)
    d.chmod(0o755)
    assert _mode(d) == 0o755

    rng = np.random.default_rng(3)
    publish(tmp_path, GROUP, **_scope(rng, 4))
    assert _mode(d) == DIR_MODE


def test_the_lock_file_is_owner_only(tmp_path):
    """The three CodeQL actually flagged. It holds no data - flock needs a file
    to exist and nothing more - but it sits in the directory with the facts,
    and a mode is a claim about what may read it."""
    from echo_memory.index.maintain import _probe_free

    d = scope_dir(tmp_path, GROUP)
    assert _probe_free(d) is True
    lock = d / ".publish.lock"
    assert lock.exists()
    assert _mode(lock) == FILE_MODE


def test_a_tight_umask_is_not_loosened(tmp_path, monkeypatch):
    """The mode passed to `os.open` is a ceiling the umask lowers, never a
    floor it raises. An operator running at 0o077 must not come out with
    anything more permissive than they asked for."""
    old = __import__("os").umask(0o077)
    try:
        rng = np.random.default_rng(4)
        publish(tmp_path, GROUP, **_scope(rng, 6))
        for path in scope_dir(tmp_path, GROUP).iterdir():
            assert _mode(path) & 0o077 == 0, path.name
    finally:
        __import__("os").umask(old)


@pytest.mark.parametrize("keep", [0, 1])
def test_collect_leaves_the_survivors_owner_only(tmp_path, keep):
    rng = np.random.default_rng(5)
    for _ in range(3):
        publish(tmp_path, GROUP, **_scope(rng, 4))
    collect(tmp_path, GROUP, keep=keep)
    for path in scope_dir(tmp_path, GROUP).iterdir():
        assert _mode(path) == FILE_MODE, path.name


def test_nothing_anywhere_under_the_root_is_group_or_world_readable(tmp_path):
    """Walk the whole root, both formats, every depth.

    The tests above check one scope directory with `iterdir()`, which is a
    narrower version of the mistake that caused the original bug. That bug was
    not "we forgot to set a mode" - it was that the thing enumerating the
    files did not enumerate the segments. CodeQL found the lock files, because
    those carry a literal mode, and could not see the segments, which inherit
    the umask; the segments are the half holding the data.

    So this enumerates by walking rather than by naming, under a deliberately
    hostile umask, and covers Echo Graph as well as Echo Index - a second
    format is a second chance for a file to be created the wrong way, and
    `iterdir()` of one index scope would never look at it.
    """
    import os

    old = os.umask(0o000)
    try:
        rng = np.random.default_rng(7)
        publish(tmp_path, GROUP, **_scope(rng, 12))
        publish(tmp_path, "another-scope", **_scope(rng, 5))

        nodes = [10, 11, 12]
        edges = [(100, 10, 11, None, 1, T_OPEN), (101, 11, 12, None, 2, T_OPEN)]
        node_ids = np.asarray(sorted(nodes), dtype=np.int64)
        local = {int(n): i for i, n in enumerate(node_ids)}
        publish_graph(
            tmp_path,
            GROUP,
            node_ids=node_ids,
            edge_ids=np.asarray([e[0] for e in edges], dtype=np.int64),
            src=np.asarray([local[e[1]] for e in edges], dtype=np.int32),
            dst=np.asarray([local[e[2]] for e in edges], dtype=np.int32),
            t_valid=np.asarray([e[4] for e in edges], dtype=np.int64),
            t_invalid=np.asarray([e[5] for e in edges], dtype=np.int64),
            hint=np.full(len(edges), HINT_NONE, dtype=np.int8),
            conf=np.full(len(edges), 0.9, dtype=np.float32),
        )
    finally:
        os.umask(old)

    files, dirs = [], []
    for path in tmp_path.rglob("*"):
        (dirs if path.is_dir() else files).append(path)

    leaked = [str(p.relative_to(tmp_path)) for p in files + dirs if _mode(p) & 0o077]
    assert not leaked, (
        f"these are readable outside the owner under umask 0: {leaked}. Every one of them "
        "carries somebody's facts or sits beside them."
    )

    # Vacuous over an empty tree, and a publish that wrote nothing would pass.
    suffixes = {p.suffix for p in files}
    assert ".eix" in suffixes, f"no index segment was written: {sorted(suffixes)}"
    assert ".egr" in suffixes, f"no graph segment was written: {sorted(suffixes)}"
    assert len(files) >= 4, [str(p.relative_to(tmp_path)) for p in files]
