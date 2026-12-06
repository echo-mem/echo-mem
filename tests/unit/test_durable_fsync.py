"""The fsync fallback, which no platform exercises on its own.

`durable_fsync` has three paths and any one machine runs at most two of them:

- macOS: `F_FULLFSYNC` succeeds, and `os.fsync` is never reached.
- Linux: `F_FULLFSYNC` does not exist, so only `os.fsync` runs.
- Either, on NFS or some external volumes: `F_FULLFSYNC` raises ENOTSUP and
  the call falls back.

The third is the one that matters most and the one nobody tests, because it
needs a filesystem no CI runner mounts. It is also where a bug would be
worst: a publish on a network volume is already the least durable case, and
an exception escaping here would fail the publish outright rather than
degrade it.

So all three are forced here rather than waited for.
"""

from __future__ import annotations

import errno
import fcntl
import os

import pytest

from echo_segment import layout


def _write(tmp_path):
    p = tmp_path / "f"
    fh = open(p, "wb")  # noqa: SIM115 - the test owns the lifetime
    fh.write(b"durable")
    fh.flush()
    return fh


def test_it_uses_full_fsync_when_the_platform_has_it(tmp_path, monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(layout, "_FULLFSYNC", 51)
    monkeypatch.setattr(layout.fcntl, "fcntl", lambda fd, op, *a: calls.append(op))
    monkeypatch.setattr(layout.os, "fsync", lambda fd: pytest.fail("plain fsync was used"))
    with _write(tmp_path) as fh:
        layout.durable_fsync(fh.fileno())
    assert calls == [51], calls


def test_it_falls_back_when_the_filesystem_refuses(tmp_path, monkeypatch):
    """ENOTSUP must degrade, not fail the publish."""
    plain: list[int] = []

    def refuse(fd, op, *a):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(layout, "_FULLFSYNC", 51)
    monkeypatch.setattr(layout.fcntl, "fcntl", refuse)
    monkeypatch.setattr(layout.os, "fsync", plain.append)
    with _write(tmp_path) as fh:
        layout.durable_fsync(fh.fileno())
        assert plain == [fh.fileno()], plain


def test_einval_also_falls_back(tmp_path, monkeypatch):
    """Some volumes answer EINVAL rather than ENOTSUP for the same reason."""
    plain: list[int] = []

    def refuse(fd, op, *a):
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(layout, "_FULLFSYNC", 51)
    monkeypatch.setattr(layout.fcntl, "fcntl", refuse)
    monkeypatch.setattr(layout.os, "fsync", plain.append)
    with _write(tmp_path) as fh:
        layout.durable_fsync(fh.fileno())
        assert plain == [fh.fileno()], plain


def test_a_platform_without_full_fsync_uses_plain_fsync(tmp_path, monkeypatch):
    """Linux. `_FULLFSYNC` is None and the fcntl is never attempted."""
    plain: list[int] = []
    monkeypatch.setattr(layout, "_FULLFSYNC", None)
    monkeypatch.setattr(
        layout.fcntl, "fcntl", lambda *a: pytest.fail("fcntl attempted without F_FULLFSYNC")
    )
    monkeypatch.setattr(layout.os, "fsync", plain.append)
    with _write(tmp_path) as fh:
        layout.durable_fsync(fh.fileno())
        assert plain == [fh.fileno()], plain


def test_it_really_syncs_on_this_machine(tmp_path):
    """Unmocked, so a signature or constant that is wrong for this platform
    fails here rather than silently doing nothing in production."""
    with _write(tmp_path) as fh:
        layout.durable_fsync(fh.fileno())
    assert (tmp_path / "f").read_bytes() == b"durable"


def test_this_platforms_constant_matches_fcntl(tmp_path):
    expected = getattr(fcntl, "F_FULLFSYNC", None)
    assert layout._FULLFSYNC == expected, (
        f"layout._FULLFSYNC is {layout._FULLFSYNC!r} but fcntl says {expected!r}; "
        "the durability path is choosing on a stale constant"
    )
    if os.uname().sysname == "Darwin":
        assert layout._FULLFSYNC is not None, "macOS has F_FULLFSYNC and it must be used"
