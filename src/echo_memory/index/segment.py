"""The vector segment: Echo Index's own format on top of the shared layout.

The generic half of this - sections, alignment, the header rules, atomic
publish - moved to `echo_segment`, which Echo Graph uses too. What stays here
is only what is specific to storing vectors: this format's magic string, its
header struct, its section list, and the mapped view over it.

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
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Final, Self

import numpy as np

from echo_segment import (
    ALIGN,
    BOM,
    DIR_MODE,
    FILE_MODE,
    HEADER_BYTES,
    T_OPEN,
    Section,
    SegmentArrays,
    map_sections,
    plan_sections,
    read_header,
    secure_dir,
    write_sections,
)
from echo_segment.errors import SegmentError

__all__ = [
    "ALIGN",
    "BOM",
    "DIR_MODE",
    "FILE_MODE",
    "FORMAT_VERSION",
    "HEADER_BYTES",
    "MAGIC",
    "T_OPEN",
    "Section",
    "Segment",
    "SegmentArrays",
    "SegmentError",
    "map_sections",
    "plan_sections",
    "read_header",
    "secure_dir",
    "write_sections",
    "write_segment",
]

# "ECHOIX" then a format version. Bumping this is how an incompatible layout
# change is announced; a reader that does not recognise the version refuses
# rather than guessing, because the arrays after the header are raw bytes and
# a wrong guess reads as plausible numbers.
MAGIC: Final = b"ECHOIX\x01\x00"
FORMAT_VERSION: Final = 1

_HEADER_STRUCT: Final = struct.Struct("<8sIIQIIQ24x")

def _vector_sections(n: int, dim: int) -> list[Section]:
    """Echo Index's arrays, in file order."""
    return [
        ("vectors", np.float32, (n, dim)),
        ("edge_ids", np.int64, (n,)),
        ("t_valid", np.int64, (n,)),
        ("t_invalid", np.int64, (n,)),
        ("conf", np.float32, (n,)),
    ]


def write_segment(
    path: Path,
    *,
    vectors: np.ndarray,
    edge_ids: np.ndarray,
    t_valid: np.ndarray,
    t_invalid: np.ndarray,
    conf: np.ndarray,
) -> None:
    """Write one Echo Index segment, atomically.

    The atomicity, the dtype and shape checks and the layout all come from
    `write_sections`; what is here is the part that is specific to vectors -
    the dimension and finiteness checks, and the header.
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

    write_sections(
        path,
        header=_HEADER_STRUCT.pack(MAGIC, FORMAT_VERSION, dim, n, 0, 0, BOM),
        sections=_vector_sections(n, dim),
        arrays={
            "vectors": vectors,
            "edge_ids": edge_ids,
            "t_valid": t_valid,
            "t_invalid": t_invalid,
            "conf": conf,
        },
    )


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
        magic, version, dim, n, _f0, _f1, bom = read_header(path, _HEADER_STRUCT)
        if magic != MAGIC:
            raise SegmentError(f"{path} is not an Echo segment (magic {magic!r})")
        if version != FORMAT_VERSION:
            raise SegmentError(
                f"{path} is format version {version}, this build reads "
                f"{FORMAT_VERSION}. Rebuild the segment; it is derived data."
            )
        if bom != BOM:
            raise SegmentError(
                f"{path} was written with a different byte order. Segments are "
                "native-endian and machine-local by design. Rebuild it here."
            )

        self._mm, views = map_sections(path, _vector_sections(n, dim))
        self.arrays = SegmentArrays(**views)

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
