"""Echo Index and Echo Graph: the storage layers echo-mem reads through.

Postgres remains the system of record. Everything under this package is a
*derived* structure rebuilt from it, which is the property that makes the
whole approach safe to adopt: a bug in an index here costs a rebuild, never
data. Nothing in this package is ever the only copy of anything.
"""

from echo_memory.index.errors import EchoIndexError, SegmentError
from echo_memory.index.segment import T_OPEN
from echo_memory.index.vector import (
    DEFAULT_MAX_SCAN,
    Hit,
    Manifest,
    ScopeIndex,
    collect,
    publish,
)

__all__ = [
    "DEFAULT_MAX_SCAN",
    "T_OPEN",
    "EchoIndexError",
    "Hit",
    "Manifest",
    "ScopeIndex",
    "SegmentError",
    "collect",
    "publish",
]
