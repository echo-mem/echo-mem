"""The memory-mapped segment format: sections, alignment, headers, atomicity.

This is the half that has no opinion about what it is storing. Echo Index
puts vectors in a segment and Echo Graph puts a CSR in one; everything about
*where each array starts*, that a half-written file is never observable, that
a file whose length disagrees with its header is refused rather than read, and
that the reader computes its offsets with the same function the writer used,
is identical for both and lives here.

Two copies of a layout calculation are one copy waiting to disagree, and the
symptom of disagreement is not an error - it is a neighbouring array's bytes
reinterpreted as the one you asked for. So there is one copy, and it is this.

A caller supplies its own magic string, its own header struct and its own list
of sections. This module supplies the rules they all have to obey.
"""

from __future__ import annotations

import fcntl
import os
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, TypeAlias

import numpy as np

from echo_segment.errors import SegmentError

# 64 bytes, which is a cache line on every architecture this runs on. Aligning
# each array to it means a scan never straddles a line it did not need, and it
# leaves numpy free to use aligned loads.
ALIGN: Final = 64
HEADER_BYTES: Final = 64

# The sentinel for "this fact has not been superseded". The fact edge stores
# t_invalid as NULL for that case; NULL has no representation in a fixed-width
# array, and the alternative - a parallel validity bitmap - is a second array
# that can disagree with the first. INT64_MAX compares correctly against any
# real timestamp under the same `t_invalid > as_of` test the SQL uses, so the
# predicate is identical in both engines rather than merely equivalent.
T_OPEN: Final = np.iinfo(np.int64).max

# The byte-order mark, written into the header and checked on read.
#
# Public, because every format built on this layout writes it into its own
# header struct: both Echo Index and Echo Graph pack it, and a second copy of
# the constant is a second thing that can disagree about endianness.
BOM: Final = 0x0102030405060708

# macOS only. `fsync` there does not flush the drive's write cache; the man
# page names this fcntl as the one that does. Absent on Linux, where fsync
# already carries the guarantee.
_FULLFSYNC: Final = getattr(fcntl, "F_FULLFSYNC", None)

# Owner only, on every file and directory this package creates.
#
# A segment is a verbatim projection of somebody's facts - their vectors, their
# edge ids, when each was valid. On a shared machine the default umask makes
# that world readable, which it was: a 785 KB `seg-000001.eix` landed as
# `-rw-r--r--`. For a product whose entire proposition is that memory stays on
# your machine, "on your machine and legible to every account on it" is not the
# same promise.
#
# CodeQL found the lock files, because those carry a literal mode. It could not
# see the segments, which inherit the umask, and the segments are the half that
# holds the data. Centralised here so a new file in this package cannot quietly
# pick up a different answer.
FILE_MODE: Final = 0o600
DIR_MODE: Final = 0o700


@dataclass(frozen=True, slots=True)
class SegmentArrays:
    """Everything one scope's segment holds, as views into the mapping.

    These are memory-mapped views, not copies. They stay valid as long as the
    `Segment` that produced them is open, and reading one touches the page
    cache rather than allocating. A caller that wants to keep a row past the
    segment's life has to copy it.
    """

    vectors: np.ndarray      # float32[n, dim]
    edge_ids: np.ndarray     # int64[n]
    t_valid: np.ndarray      # int64[n]
    t_invalid: np.ndarray    # int64[n]
    conf: np.ndarray         # float32[n]

    @property
    def n(self) -> int:
        return int(self.vectors.shape[0])

    @property
    def dim(self) -> int:
        return int(self.vectors.shape[1])


def durable_fsync(fd: int) -> None:
    """Flush this descriptor all the way to stable storage.

    `os.fsync` is not that on macOS. From `fsync(2)`: the call pushes data to
    the drive, but "Mac OS X provides the F_FULLFSYNC fcntl" for applications
    "that require a strict ordering of writes", because fsync alone leaves the
    data in the drive's own write cache. A database that stops at `os.fsync`
    on Darwin has a weaker durability guarantee than the same code on Linux,
    and nothing in the API says so.

    That matters here because a segment publish is a sequence whose ORDER is
    the correctness argument: the data file must be on disk before the
    manifest that names it. Lose that ordering to a drive cache and a crash
    can leave a manifest pointing at a file whose contents never arrived.

    F_FULLFSYNC is not universally supported - network filesystems and some
    external volumes return ENOTSUP or EINVAL - so a refusal falls back to
    the plain fsync that every platform has. The fallback is a weaker promise
    on those filesystems and that is worth knowing rather than hiding, but it
    is still strictly better than not trying.
    """
    if _FULLFSYNC is not None:
        try:
            fcntl.fcntl(fd, _FULLFSYNC)
            return
        except OSError:
            # ENOTSUP/EINVAL on filesystems that cannot honour it. Fall
            # through rather than failing a publish over a durability
            # upgrade the volume does not offer.
            pass
    os.fsync(fd)


def secure_dir(path: Path) -> Path:
    """Create a directory owner-only, and make an existing one owner-only.

    `mkdir(mode=...)` is masked by the umask and does nothing at all to a
    directory that already exists, so an index root created before this change
    would keep its old mode forever. The chmod is the half that actually fixes
    a deployed store.
    """
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    try:
        path.chmod(DIR_MODE)
    except OSError:
        # A root on a filesystem without Unix permissions, or one owned by
        # somebody else. Not a reason to fail a build that otherwise works.
        pass
    return path


def _aligned(offset: int) -> int:
    """The next offset at or after `offset` that is ALIGN-aligned."""
    return (offset + ALIGN - 1) // ALIGN * ALIGN


#: One array in a segment: its name, its dtype, and its shape. A format is a
#: list of these and nothing else, which is what lets the writer and the
#: reader be handed the same description rather than each holding their own.
Section: TypeAlias = tuple[str, Any, tuple[int, ...]]


def _count(shape: tuple[int, ...]) -> int:
    """Elements in an array of this shape. `()` is one element, not zero."""
    total = 1
    for extent in shape:
        total *= int(extent)
    return total


def plan_sections(sections: Sequence[Section]) -> tuple[dict[str, int], int]:
    """Where each array starts, and how long the whole file is.

    One function computes this for both the writer and the reader. They were
    briefly two functions that agreed, which is a way of saying they were one
    function waiting to disagree: the first change to the layout would have
    had to be made twice, and a reader that computes a different offset than
    the writer used does not fail, it returns the neighbouring array's bytes
    reinterpreted as floats.
    """
    offsets: dict[str, int] = {}
    cursor = _aligned(HEADER_BYTES)
    for name, dtype, shape in sections:
        offsets[name] = cursor
        cursor = _aligned(cursor + np.dtype(dtype).itemsize * _count(shape))
    return offsets, cursor


def write_sections(
    path: Path,
    *,
    header: bytes,
    sections: Sequence[Section],
    arrays: Mapping[str, np.ndarray],
) -> None:
    """Write one segment, atomically.

    The write goes to a sibling temporary file, is flushed and fsynced, and
    only then renamed over `path`. `os.replace` is atomic within a filesystem,
    so a reader either sees the whole previous generation or the whole new
    one. A half-written segment is not a state any reader can observe, which
    matters more here than it would for a cache: these arrays are positional,
    so a torn write does not produce missing rows, it produces rows whose
    vector belongs to one fact and whose id belongs to another - or, in a CSR,
    an `indptr` from one generation indexing an `indices` from the next.

    The directory is fsynced too. Renaming durably is two operations on most
    filesystems - the rename itself, and the directory entry - and skipping
    the second means a crash can leave the manifest pointing at a file whose
    name exists and whose contents do not.
    """
    if len(header) != HEADER_BYTES:
        raise SegmentError(
            f"header is {len(header)} bytes, the format reserves {HEADER_BYTES}. "
            "Every array offset is measured from the end of the header, so a "
            "short one shifts the whole file."
        )

    for name, dtype, shape in sections:
        arr = arrays[name]
        want = np.dtype(dtype)
        if arr.dtype != want:
            raise SegmentError(
                f"{name} has dtype {arr.dtype}, expected {want}. "
                "Cast before calling rather than here: an implicit cast on the "
                "write path hides a caller that built the wrong array."
            )
        if arr.shape != shape:
            raise SegmentError(f"{name} has shape {arr.shape}, expected {shape}")
        if not arr.flags["C_CONTIGUOUS"]:
            raise SegmentError(f"{name} is not C-contiguous")

    offsets, total = plan_sections(sections)

    secure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        # os.open with an explicit mode rather than open(): the builtin
        # creates at 0o666 and lets the umask decide, and the umask is not
        # this package's to assume.
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(header)
            for name, _dtype, _shape in sections:
                fh.seek(offsets[name])
                fh.write(arrays[name].tobytes(order="C"))
            fh.truncate(total)
            fh.flush()
            durable_fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        durable_fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_header(path: Path, layout: struct.Struct) -> tuple:
    """The first HEADER_BYTES of a segment, unpacked.

    Separate from mapping the arrays because the header is what says how long
    the arrays are: a reader has to have it before it can plan the sections it
    is about to check the file's length against.
    """
    size = path.stat().st_size
    if size < HEADER_BYTES:
        raise SegmentError(f"{path} is {size} bytes, shorter than a header")
    with open(path, "rb") as fh:
        raw = fh.read(HEADER_BYTES)
    return layout.unpack(raw)


def map_sections(
    path: Path, sections: Sequence[Section]
) -> tuple[np.memmap, dict[str, np.ndarray]]:
    """Map a segment and return a view per array.

    The length check is exact, not "at least". A file LONGER than its header
    describes is not a harmless file with padding: the header is the only
    thing saying where each array starts, so a longer file means either the
    header was edited to describe fewer rows than were written, or something
    appended to a segment that is supposed to be immutable. Both of those
    produce a confident answer over the wrong bytes, and `size < total` waved
    both through.
    """
    offsets, total = plan_sections(sections)
    size = path.stat().st_size
    if size != total:
        verb = "is truncated at" if size < total else "has trailing bytes,"
        described = " ".join(f"{name}{tuple(s)}" for name, _d, s in sections)
        raise SegmentError(
            f"{path} {verb} {size} bytes; {described} describes exactly {total}. "
            "A segment is immutable and rebuildable, so this is repaired by "
            "rebuilding the scope, never by reading on."
        )

    mm = np.memmap(path, dtype=np.uint8, mode="r")
    views: dict[str, np.ndarray] = {}
    for name, dtype, shape in sections:
        start = offsets[name]
        stop = start + _count(shape) * np.dtype(dtype).itemsize
        views[name] = mm[start:stop].view(dtype).reshape(shape)
    return mm, views


