"""The index's exception names, which are `echo_segment`'s exceptions.

These used to be defined here. They moved to `echo_segment` when the segment
format became a standalone package, and this module re-exports them rather
than redefining them, because two classes with the same name are worse than
one with the wrong name: `except SegmentError` then catches an exception that
some other module never raises, and the failure looks like the error not
happening at all.

`EchoIndexError` is an alias for `StoreError`, not a subclass of it. A caller
that writes `except EchoIndexError` is saying "this index cannot answer,
rebuild it", and that has to keep catching segment corruption, which is the
contract `cli/index_cmd.py` relies on.
"""

from __future__ import annotations

from echo_segment.errors import SegmentError, StoreError

EchoIndexError = StoreError

__all__ = ["EchoIndexError", "SegmentError", "StoreError"]
