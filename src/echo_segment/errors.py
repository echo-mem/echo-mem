"""One exception type for "this derived structure is broken, rebuild it".

Every failure a caller can get from a segment-backed structure means the same
thing and has the same remedy. A corrupt segment and a manifest that disagrees
with it are not different problems to a caller: the structure is derived data,
so the answer to either is to rebuild it, and the answer to neither is to
carry on reading.

`StoreError` is the base deliberately, rather than one exception per library.
A caller that wants to catch "this cannot answer, rebuild it" names one type
and cannot silently miss a second one added later. `SegmentError` keeps its
own name because a corrupt file is worth telling apart in a log, but it is a
subclass, so catching `StoreError` catches it.
"""

from __future__ import annotations


class StoreError(RuntimeError):
    """The structure cannot answer. It is derived data; rebuild the scope."""


class SegmentError(StoreError):
    """A segment file is unreadable, truncated, inconsistent, or not ours."""


__all__ = ["SegmentError", "StoreError"]
