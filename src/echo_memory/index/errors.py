"""One exception type for "this index is broken, rebuild the scope".

Both failures a caller can get from this package mean the same thing and have
the same remedy. A corrupt segment and a manifest that disagrees with it are
not different problems to a caller - the index is derived data, so the answer
to either is to rebuild it, and the answer to neither is to carry on reading.

They were briefly two unrelated exception types, which meant a caller that
wanted to catch "the index is unusable" had to name both and would silently
miss one when a third was added. `SegmentError` stays as its own name because
a corrupt file and an inconsistent manifest are worth telling apart in a log,
but it is a subclass, so catching `EchoIndexError` catches everything.
"""

from __future__ import annotations


class EchoIndexError(RuntimeError):
    """The index cannot answer. It is derived data; rebuild the scope."""


class SegmentError(EchoIndexError):
    """A segment file is unreadable, truncated, inconsistent, or not ours."""


__all__ = ["EchoIndexError", "SegmentError"]
