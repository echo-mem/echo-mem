"""echo-segment: the immutable, memory-mapped segment format.

A segment is one file holding every array for one scope at one generation,
laid out so the whole thing can be mapped and read without copying or
deserialising anything. This package owns the rules that make that safe:
where each array starts, that a half-written file is never observable, that a
file whose length disagrees with its header is refused rather than read, and
that the reader computes its offsets with the same function the writer used.

It has no opinion about what the arrays mean. `echo_index` stores vectors in a
segment and `echo_graph` stores a compressed sparse row in one; both supply
their own magic string, their own header struct and their own section list,
and both obey the rules here.

Nothing in this package imports a database driver, and nothing in it knows
what a fact, a memory or an agent is.
"""

from __future__ import annotations

from echo_segment.errors import SegmentError, StoreError
from echo_segment.layout import (
    ALIGN,
    BOM,
    DIR_MODE,
    FILE_MODE,
    HEADER_BYTES,
    T_OPEN,
    Section,
    SegmentArrays,
    durable_fsync,
    map_sections,
    plan_sections,
    read_header,
    secure_dir,
    write_sections,
)

__all__ = [
    "ALIGN",
    "BOM",
    "DIR_MODE",
    "FILE_MODE",
    "HEADER_BYTES",
    "T_OPEN",
    "Section",
    "SegmentArrays",
    "SegmentError",
    "StoreError",
    "durable_fsync",
    "map_sections",
    "plan_sections",
    "read_header",
    "secure_dir",
    "write_sections",
]
