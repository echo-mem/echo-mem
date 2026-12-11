"""echo-index: exact vector search over memory-mapped, per-scope segments.

For the shape of problem where every query is scoped to one partition and the
partitions are small. Not an approximate index, and deliberately so.

    from pathlib import Path
    import numpy as np
    from echo_index import ScopeIndex, write_segment

    vectors = np.random.rand(1000, 384).astype(np.float32)
    ids = np.arange(1000, dtype=np.int64)
    write_segment(Path("seg-000001.eix"), vectors=vectors, item_ids=ids)

    with ScopeIndex.open(Path("."), "my-scope") as idx:
        for hit in idx.search(query, limit=10):
            print(hit.edge_id, hit.score)

Why exact rather than approximate
---------------------------------
Measured 2026-12-03, 1,082 vectors of 384 dimensions, warm cache:

    pgvector HNSW, iterative_scan=strict_order   0.312 ms   recall 0.633
    pgvector HNSW, iterative_scan=relaxed_order  0.290 ms   recall 1.000
    exact scan, every index scan disabled        0.307 ms   recall 1.000
    the same vectors as a contiguous float32     0.007 ms   recall 1.000

The three Postgres figures agree because all three pay the same cost: heap
tuple deserialisation, varlena decoding and executor overhead, per row. The
arithmetic was never the expensive part. An approximate index competing
against seven microseconds has nothing to win and recall to lose, so there is
no ANN structure here and no parameter that can be set wrong. Recall is
1.000 by construction.

Where this is the wrong tool
----------------------------
One large unpartitioned corpus. A flat scan is linear, so at a few million
vectors in a single scope an ANN index is the correct answer and this is not.
The design point is many small scopes, roughly 500 to 200,000 vectors each,
each queried on its own.
"""

from __future__ import annotations

from echo_index.format import (
    FORMAT_VERSION,
    MAGIC,
    Segment,
    write_segment,
)
from echo_index.search import (
    DEFAULT_MAX_SCAN,
    MANIFEST_NAME,
    Hit,
    Manifest,
    ScopeIndex,
    collect,
    collect_generations,
    publish,
    publish_lock,
    scope_dir,
    write_manifest_atomically,
)
from echo_segment.errors import SegmentError, StoreError

# Historical name, kept because callers catch it. It is an alias rather than a
# subclass so that `except EchoIndexError` still catches segment corruption.
EchoIndexError = StoreError

__all__ = [
    "DEFAULT_MAX_SCAN",
    "FORMAT_VERSION",
    "MAGIC",
    "MANIFEST_NAME",
    "EchoIndexError",
    "Hit",
    "Manifest",
    "ScopeIndex",
    "Segment",
    "SegmentError",
    "StoreError",
    "collect",
    "collect_generations",
    "publish",
    "publish_lock",
    "scope_dir",
    "write_manifest_atomically",
    "write_segment",
]
