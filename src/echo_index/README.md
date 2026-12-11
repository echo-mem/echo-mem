# echo-index

Exact vector search over immutable, memory-mapped, per-scope segment files.

No approximate index. No quantisation. No parameter that can be set wrong.
Recall is 1.000 by construction.

```python
import numpy as np
from pathlib import Path
from echo_index import ScopeIndex, publish

vectors = np.random.rand(1000, 384).astype(np.float32)
vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)

publish(
    Path("./index"), "tenant-42",
    vectors=vectors,
    edge_ids=np.arange(1000, dtype=np.int64),
    t_valid=np.ones(1000, dtype=np.int64),
    t_invalid=np.full(1000, 2**63 - 1, dtype=np.int64),
    conf=np.full(1000, 1.0, dtype=np.float32),
    watermark=0,
)

idx = ScopeIndex.open(Path("./index"), "tenant-42")  # None if not built yet
if idx is not None:
    with idx:
        for hit in idx.search(query, limit=10):
            print(hit.edge_id, hit.score)
```

`open()` returns `None` rather than raising when a scope has no segment. That
is the ordinary state between a scope's first write and its first build, not
an error. `search` also takes `as_of` to read the scope as it stood at a past
moment, and `floor` to drop everything below a score.

## Read this part first

**This is not a drop-in replacement for pgvector, and the limits below are
not future work.** What it replaces is narrower and worth stating exactly:

> scoped exact k-nearest-neighbour over one partition, where the vectors are
> derived from a system of record that stays authoritative.

A segment is derived data. **A segment is never a backup and never a source
of truth.** If you lose one, you rebuild it from the store that owns the
vectors. If you treat one as primary storage you will lose data the first
time a file is bad, and nothing here will stop you.

What pgvector does that this cannot:

| | pgvector | echo-index |
|---|---|---|
| a committed write is searchable | immediately | at the next build |
| durability, replication, PITR | WAL-logged | none; machine-local derived data |
| joins, CTEs, aggregates around the search | yes | no: returns `(id, score)`, caller hydrates |
| search across every partition at once | yes | not expressible; it is N scans |
| one large unpartitioned corpus | the right tool | the case this is worst at |
| approximate search when you need it | HNSW, IVFFlat | no answer; use pgvector |
| sparse, half-precision, binary vectors | yes | float32 only |
| already installed on your managed Postgres | almost everywhere | a dependency you adopt |

## Why exact, and where that stops being true

The arithmetic was never the cost. Measured 2026-12-03, 1,082 vectors of 384
dimensions, warm cache, same data in every row:

| path | latency | recall |
|---|---|---|
| pgvector HNSW, `iterative_scan=strict_order` | 0.312 ms | 0.633 |
| pgvector HNSW, `iterative_scan=relaxed_order` | 0.290 ms | 1.000 |
| Postgres exact scan, index scans disabled | 0.307 ms | 1.000 |
| **the same vectors as contiguous float32** | **0.007 ms** | **1.000** |

The three Postgres figures agree with each other because all three are
dominated by the same thing: heap tuple deserialisation, varlena decoding and
executor overhead, paid per row. An approximate index competing against seven
microseconds has nothing to win and recall to lose.

**A flat scan is linear, so this stops being the right design as a scope
grows.** The published crossover, which we did not measure and are citing
rather than claiming: Jimmy Lin, [arXiv:2409.06464](https://arxiv.org/abs/2409.06464),
on an M1 Ultra with a SIMD-enabled flat baseline, finds the difference
"negligible" below 100,000 vectors, 2-3x between 100,000 and 1,000,000, and
up to an order of magnitude above that. Past roughly a million vectors in one
scope, use an approximate index.

## Why a partition rather than a filter

Every query here names exactly one scope, so the partition **is** the
predicate. There is no filtered search left to get wrong.

That is not our idea. pgvector's own documentation says sharing an
approximate index between tenants "means vectors from one tenant can affect
recall (and speed) for other tenants" and recommends partitioning. And the
SIGMOD 2026 experimental study of attribute filtering in ANN search
([arXiv:2508.16263](https://arxiv.org/abs/2508.16263), 10 algorithms, 4
datasets to 10M, selectivity swept to 0.1%) concludes that below 1%
selectivity the right answer is partition-and-scan, because graph indexes
fail structurally there: the filtered subgraph disconnects and monotonic
search cannot reach valid candidates.

## What is deliberately absent

**Binary codes.** The first design quantised each vector to 384 bits and used
a RaBitQ-style error bound to exclude candidates without rescoring them.
Measured against 2,093 real MiniLM embeddings, the empirical estimator error
came out **4.3x wider** than the theory predicts, a bound sound enough never
to drop a true top-10 member pruned only **52%** of a 500-vector scope, and
ranking on the codes alone scored recall@10 of **0.740**. It was killed before
it was built. Re-run the spike before revisiting it, and only if the encoder
changes.

**Tuning knobs.** pgvector's HNSW has `m`, `ef_construction` and `ef_search`;
IVFFlat has `lists` and `probes`. Six dials trading recall for speed. There
are none here, because there is no recall to trade.

## Guarantees, and exactly how far they go

- **Atomic publish.** A half-written segment is never observable: data file
  written to a sibling temp, fsynced, renamed, directory fsynced; then the
  manifest, same way. A crash between the two leaves an orphan segment, which
  is collectable, never a manifest naming a file that is not there.
- **Durable fsync.** `F_FULLFSYNC` on macOS, where plain `fsync` does not
  flush the drive's write cache. Falls back where a filesystem refuses it,
  which is a weaker promise on those filesystems.
- **Refusal over guessing.** A file whose length disagrees with its header, a
  wrong magic, a wrong byte order or a wrong format version is refused. The
  arrays are raw bytes and a wrong guess reads as plausible numbers.
- **Non-finite values refused at write.** NaN compares false against
  everything, so a NaN row is neither ranked nor excluded: it displaces a real
  answer silently.
- **Owner-only files.** Every file 0600, every directory 0700, enforced by a
  test that walks the whole root under `umask(0)` rather than naming files.
- **Zero copy.** The mapped arrays are views. A test asserts `OWNDATA is
  False`, because a copy is exactly as correct and silently undoes the only
  performance claim here.

## Requirements

Python 3.11+, numpy. No database driver, and no import of anything outside
this package and `echo_segment` — enforced by a test, so that this stays
true rather than merely being true today.
