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

from echo_memory.index.segment import DIR_MODE, FILE_MODE, T_OPEN
from echo_memory.index.vector import collect, publish, scope_dir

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
