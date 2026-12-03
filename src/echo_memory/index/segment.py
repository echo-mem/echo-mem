"""The on-disk format both Echo Index and Echo Graph are built from.

A segment is one immutable file holding every array for one scope at one
generation, laid out so the whole thing can be memory-mapped and scored
without copying or deserialising anything.

Why a file at all, when Postgres already holds the vectors
----------------------------------------------------------
Because the arithmetic was never the cost. Measured 2026-12-03 on the live
store, scope `benchmark:scratch`, 1,082 vectors, warm cache:

    pgvector HNSW, iterative_scan=strict_order   0.312 ms   recall 0.633
    pgvector HNSW, iterative_scan=relaxed_order  0.290 ms   recall 1.000
    exact scan, every index scan disabled        0.307 ms   recall 1.000
    the same vectors as a contiguous float32     0.007 ms   recall 1.000

The index bought nothing. The three Postgres numbers agree with each other
because all three are dominated by the same thing: heap tuple deserialisation,
varlena decoding and executor overhead, paid per row. The fourth number is the
same 1,082 dot products with none of that, and it is 43x faster.

So a segment exists to get the vectors out of the row store and into a shape
where a scan is a single BLAS call. That is the whole idea. Nothing in here
approximates anything.

What is deliberately NOT in this format
---------------------------------------
Binary codes. The original design quantised each vector to 384 bits and used a
RaBitQ-style error bound to exclude candidates without rescoring them. Measured
2026-12-03 against 2,093 real embeddings from the live store, the empirical
estimator error is 4.3x wider than the theory predicts, because the theory
assumes a random rotation makes residuals look like uniform random directions
and MiniLM embeddings do not. A bound wide enough to be sound prunes 52% of a
500-vector scope, so half of it gets rescored anyway - to save part of an
operation that costs 7 microseconds. Ranking by the estimate alone, with no
rescore at all, gives recall@10 of 0.740.

It was measured before it was built, and it is not here.

Layout
------
    offset 0     header, 64 bytes, see HEADER_DTYPE
    then, each aligned up to ALIGN:
      vectors    float32[n, dim]   C-order, unit-norm by construction
      edge_ids   int64[n]          the graphid, as an integer
      t_valid    int64[n]          second granularity, as in the fact edge
      t_invalid  int64[n]          T_OPEN for "still valid", never NULL
      conf       float32[n]

Every array is positional: row i of `vectors` describes the fact whose id is
`edge_ids[i]`. There is no separate mapping to keep in sync, which is the
point - a sidecar index that can disagree with its data is the defect class
this format exists to remove.

Endianness is native and unconverted. A segment is a derived artefact rebuilt
from Postgres in seconds, never shipped between machines and never a source of
truth, so paying a byteswap on every read to support a case that does not
occur would be the wrong trade. `MAGIC` carries a byte-order mark so a file
written on one architecture and read on another is refused loudly rather than
silently scored as garbage.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Self

import numpy as np

from echo_memory.index.errors import SegmentError

# "ECHOIX" then a format version. Bumping this is how an incompatible layout
# change is announced; a reader that does not recognise the version refuses
# rather than guessing, because the arrays after the header are raw bytes and
# a wrong guess reads as plausible numbers.
MAGIC: Final = b"ECHOIX\x01\x00"
FORMAT_VERSION: Final = 1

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
_BOM: Final = 0x0102030405060708

_HEADER_STRUCT: Final = struct.Struct("<8sIIQIIQ24x")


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


def _aligned(offset: int) -> int:
    """The next offset at or after `offset` that is ALIGN-aligned."""
    return (offset + ALIGN - 1) // ALIGN * ALIGN


def _section_offsets(n: int, dim: int) -> tuple[dict[str, int], int]:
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
    for name, itemsize, count in (
        ("vectors", 4, n * dim),
        ("edge_ids", 8, n),
        ("t_valid", 8, n),
        ("t_invalid", 8, n),
        ("conf", 4, n),
    ):
        offsets[name] = cursor
        cursor = _aligned(cursor + itemsize * count)
    return offsets, cursor


def write_segment(
    path: Path,
    *,
    vectors: np.ndarray,
    edge_ids: np.ndarray,
    t_valid: np.ndarray,
    t_invalid: np.ndarray,
    conf: np.ndarray,
) -> None:
    """Write one segment, atomically.

    The write goes to a sibling temporary file, is flushed and fsynced, and
    only then renamed over `path`. `os.replace` is atomic within a filesystem,
    so a reader either sees the whole previous generation or the whole new
    one. A half-written segment is not a state any reader can observe, which
    matters more here than it would for a cache: these arrays are positional,
    so a torn write does not produce missing rows, it produces rows whose
    vector belongs to one fact and whose id belongs to another.

    The directory is fsynced too. Renaming durably is two operations on most
    filesystems - the rename itself, and the directory entry - and skipping
    the second means a crash can leave the manifest pointing at a file whose
    name exists and whose contents do not.
    """
    if vectors.ndim != 2:
        raise SegmentError(
            f"vectors is {vectors.ndim}-dimensional, expected a 2-D [n, dim] "
            "block. An empty scope is written as shape (0, dim), which still "
            "records the dimension a later generation has to match."
        )
    n, dim = int(vectors.shape[0]), int(vectors.shape[1])
    if dim == 0:
        raise SegmentError(
            "dim is 0. A zero-dimensional segment accepts every query and "
            "scores all of them 0.0, which is not an empty result - it is a "
            "ranking of everything by nothing."
        )
    if n and not np.isfinite(vectors).all():
        bad = int(np.argmax(~np.isfinite(vectors).all(axis=1)))
        raise SegmentError(
            f"row {bad} contains NaN or infinity. One non-finite value makes "
            "that row's score NaN, and NaN compares false against everything, "
            "so the row is neither ranked nor excluded - it displaces a real "
            "answer silently. Refused at the boundary rather than masked at "
            "read time, because a NaN here means the embedder produced one."
        )

    for name, arr, want_dtype, want_shape in (
        ("vectors", vectors, np.float32, (n, dim)),
        ("edge_ids", edge_ids, np.int64, (n,)),
        ("t_valid", t_valid, np.int64, (n,)),
        ("t_invalid", t_invalid, np.int64, (n,)),
        ("conf", conf, np.float32, (n,)),
    ):
        if arr.dtype != want_dtype:
            raise SegmentError(
                f"{name} has dtype {arr.dtype}, expected {np.dtype(want_dtype)}. "
                "Cast before calling rather than here: an implicit cast on the "
                "write path hides a caller that built the wrong array."
            )
        if arr.shape != want_shape:
            raise SegmentError(f"{name} has shape {arr.shape}, expected {want_shape}")
        if not arr.flags["C_CONTIGUOUS"]:
            raise SegmentError(f"{name} is not C-contiguous")

    offsets, total = _section_offsets(n, dim)
    header = _HEADER_STRUCT.pack(
        MAGIC, FORMAT_VERSION, dim, n, 0, 0, _BOM,
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(header)
            for name, arr in (
                ("vectors", vectors), ("edge_ids", edge_ids),
                ("t_valid", t_valid), ("t_invalid", t_invalid), ("conf", conf),
            ):
                fh.seek(offsets[name])
                fh.write(arr.tobytes(order="C"))
            fh.truncate(total)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class Segment:
    """One scope's arrays, memory-mapped.

    Opening is cheap: it reads 64 bytes of header and then maps the file. The
    arrays are not read until something touches them, and what gets touched on
    a query is the whole vector block, sequentially, which is the access
    pattern the page cache is best at.
    """

    __slots__ = ("_mm", "_path", "arrays")

    def __init__(self, path: Path) -> None:
        self._path = path
        size = path.stat().st_size
        if size < HEADER_BYTES:
            raise SegmentError(f"{path} is {size} bytes, shorter than a header")

        with open(path, "rb") as fh:
            raw = fh.read(HEADER_BYTES)
        magic, version, dim, n, _f0, _f1, bom = _HEADER_STRUCT.unpack(raw)
        if magic != MAGIC:
            raise SegmentError(f"{path} is not an Echo segment (magic {magic!r})")
        if version != FORMAT_VERSION:
            raise SegmentError(
                f"{path} is format version {version}, this build reads "
                f"{FORMAT_VERSION}. Rebuild the segment; it is derived data."
            )
        if bom != _BOM:
            raise SegmentError(
                f"{path} was written with a different byte order. Segments are "
                "native-endian and machine-local by design. Rebuild it here."
            )

        offsets, total = _section_offsets(n, dim)
        if size != total:
            # Exact, not "at least". A file LONGER than its header describes is
            # not a harmless file with padding: the header is the only thing
            # saying where each array starts, so a longer file means either the
            # header was edited to describe fewer rows than were written, or
            # something appended to a segment that is supposed to be immutable.
            # Both of those produce a confident answer over the wrong bytes,
            # and `size < total` waved both through.
            verb = "is truncated at" if size < total else "has trailing bytes,"
            raise SegmentError(
                f"{path} {verb} {size} bytes; n={n} dim={dim} describes exactly "
                f"{total}. A segment is immutable and rebuildable, so this is "
                "repaired by rebuilding the scope, never by reading on."
            )

        self._mm = np.memmap(path, dtype=np.uint8, mode="r")

        def view(name: str, dtype, shape) -> np.ndarray:
            start = offsets[name]
            count = int(np.prod(shape)) if shape else 0
            stop = start + count * np.dtype(dtype).itemsize
            return self._mm[start:stop].view(dtype).reshape(shape)

        self.arrays = SegmentArrays(
            vectors=view("vectors", np.float32, (n, dim)),
            edge_ids=view("edge_ids", np.int64, (n,)),
            t_valid=view("t_valid", np.int64, (n,)),
            t_invalid=view("t_invalid", np.int64, (n,)),
            conf=view("conf", np.float32, (n,)),
        )

    @property
    def path(self) -> Path:
        return self._path

    @property
    def n(self) -> int:
        return self.arrays.n

    @property
    def dim(self) -> int:
        return self.arrays.dim

    def close(self) -> None:
        """Release this segment's claim on the mapping.

        It drops references and does NOT call `mmap.close()`. Closing the
        mapping while a numpy view into it is still alive does not raise - it
        unmaps pages the view still points at, and touching that view
        afterwards segfaults the interpreter. A caller that kept a `vectors`
        slice past `close()` would take the whole process down with no
        traceback, which is a far worse failure than holding a file mapping
        slightly longer than necessary.

        Dropping the references instead means the mapping is released when the
        last view is collected. `Segment` stops using it immediately either
        way, which is what close() is for.
        """
        self._mm = None  # type: ignore[assignment]
        self.arrays = None  # type: ignore[assignment]

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
