# Echo Index

The vector index echo-mem reads through. One memory-mapped segment per scope,
scanned exactly.

It is **off by default**. `ECHO_MEMORY_INDEX=1` turns it on; with it unset, or
for any scope that has no segment, reads go down the pgvector path exactly as
they did before.

---

## Why it exists

The index this replaces was one line:

```sql
CREATE INDEX fact_embedding_hnsw_idx
    ON fact_embedding USING hnsw (embedding vector_ip_ops)
```

No `group_id`. A single global graph answering per-scope questions, which is
the filtered-ANN problem in its purest form: the index cannot see the
predicate, so Postgres either walks the graph and throws most of what it finds
away, or iterates and pays for it.

Measured at 0.05% selectivity, k=10, over 20,010 vectors with ten in scope:

| `hnsw.iterative_scan` | `ef_search` | recall@10 |
|---|---|---|
| `off` | 40 | 0.000 |
| `strict_order` | 40 | 0.300 |
| `strict_order` | 200 | 0.633 |
| `relaxed_order` | 40 | 1.000 |

Two thirds of the retrievable rows never reached fusion, under a filter shaped
like the one every real scope produces. Note the third row: `ef_search` was
already four times the fusion depth, and the documented rule for that
parameter is `ef_search >= 2D`. The rule is necessary and not sufficient.

### The index was not buying anything

Measured on the author's live store, scope of 1,082 vectors, warm cache,
repeated runs:

| path | latency | recall@10 |
|---|---|---|
| HNSW, `strict_order` | 0.312 ms | 0.633 |
| HNSW, `relaxed_order` | 0.290 ms | 1.000 |
| Postgres exact scan, index refused | 0.307 ms | 1.000 |
| the same vectors, contiguous `float32` | **0.007 ms** | 1.000 |

The three Postgres numbers agree because all three are dominated by the same
thing — heap tuple deserialisation, varlena decoding, executor overhead, paid
per row. The arithmetic was never the cost. Getting the vectors out of the row
store and into a contiguous block is **43x**, and it is the whole idea.

Scopes are small. The live store's are 1,082, 512 and 499.

---

## What it is

One file per scope per generation, memory-mapped:

```
vectors    float32[n, dim]   contiguous, unit-norm, C-order
edge_ids   int64[n]
t_valid    int64[n]
t_invalid  int64[n]          T_OPEN (INT64_MAX) means "still valid"
conf       float32[n]
```

Positional: row `i` of `vectors` describes the fact whose id is `edge_ids[i]`.
There is no separate mapping to keep in sync, which is the point — a sidecar
that can disagree with its data is the defect class this format removes.

A search is one BLAS call over the block, a validity mask, and a top-k.
Nothing is approximated, so `recall@k` is 1.0 as a property of the code path
rather than a number to re-measure whenever a setting moves. There is no
`ef_search`, no `iterative_scan`, no build parameter, and no index to rebuild
after a bulk load.

**Postgres remains the system of record.** A segment is a projection of it, so
every failure mode here resolves to rebuilding a scope and none of them to
restoring anything.

### What is deliberately absent

Binary codes. The first design quantised each vector to 384 bits and used a
RaBitQ-style error bound to exclude candidates without rescoring them. Measured
against 2,093 real embeddings from the live store **before it was built**: the
empirical estimator error is 4.3x wider than the theory predicts, because the
theory assumes a random rotation makes residuals look like uniform random
directions and MiniLM embeddings do not. A bound wide enough to be sound prunes
52% of a 500-vector scope, so half of it gets rescored anyway — to save part of
an operation that costs seven microseconds. Ranking by the estimate alone, with
no rescore, gives recall@10 of 0.740.

---

## Staleness is explicit

A segment is current as of its **watermark** and stale after it. Reads patch
the difference from Postgres, and the patch has two halves, because the obvious
one is wrong:

| half | keyed on | why |
|---|---|---|
| additions | `t_valid > watermark` | facts written since the build |
| suppressions | `t_invalid > watermark` | facts the segment still believes are live |

Supersession does not add a row. It sets `t_invalid` on a row that is already
in the segment, recorded as live because it was live when the segment was
built. Its `t_valid` never changes, so a delta that only looks for new facts
never sees it, and the retracted fact keeps coming back until something
unrelated triggers a rebuild — while every test about *writing* a supersession
keeps passing.

For a system whose distinguishing feature is bitemporal supersession, a stale
index that silently switches it off is the worst defect available.

Both halves only matter after the watermark, which gives a rule worth stating
as a proof rather than an optimisation:

> A read with `as_of <= watermark` is exact from the segment alone.

A fact retracted at `T` only differs from the segment for queries at or after
`T`, and `T` is later than the watermark by construction. **Historical reads
need no delta at all.**

The watermark is recorded deliberately *behind* the read snapshot, by
`WATERMARK_LAG` (60s). A write that began before the snapshot and commits after
it is timestamped early and invisible to it; abutting windows would drop that
fact entirely, while overlapping ones merely duplicate it, and a duplicate
dedupes by edge id where a hole does not.

---

## Operating it

```
echo-memory index status          # every scope: built? drifted how far?
echo-memory index build [scope…]  # rebuild; --stale to act only on drift
echo-memory index prune [scope…]  # drop superseded segments, never the live one
```

`status` reports **drift, not age**, because the moment to rebuild is a number
rather than a clock interval: a scope nobody writes to never needs one however
old its segment is, and a scope taking a bulk import wants two in a minute. A
retraction counts double against that budget, for the reason above.

Measured on the author's store: three scopes, 2,093 facts, **99 ms** to build
all of them, 3.1 MB on disk. That rate puts a 132,000-vector store at roughly
six seconds, which is what a cold start on an ephemeral filesystem costs.

```
echo-memory index verify          # do the two retrievers agree on YOUR data?
```

Exit code 1 if any query found a fact through SQL that the index should have
ranked and did not. That direction cannot be explained by approximation.

### It maintains itself

With the index on, `write_episode` rebuilds a scope whose drift has passed
`ECHO_MEMORY_INDEX_STALE_FRACTION` (default 0.10). That runs **after** the
episode is durable, never inside the transaction — a segment is a file and a
file does not roll back, so an aborted transaction would leave one describing
facts the database no longer has. Every failure there is swallowed: a stale
segment still answers correctly through the delta, and losing a write to an
index rebuild would be the far worse trade.

It never creates a scope's *first* segment. Maintaining what an operator chose
is predictable; spending six seconds projecting a large scope inside somebody's
`write_episode` is not. `index build` is that decision, and `index status`
lists every scope that has not had it made.

---

### One case drift cannot see

Drift compares a segment against what has been written *since* it. It assumes
the database only moves forward. Restore a backup, drop and recreate a scope,
or point the store at a different database with the same scope names, and a
segment can describe facts the database no longer has while reporting no
drift at all — because the facts it is comparing against are gone rather than
changed.

Nothing in normal operation does this. Everything in disaster recovery does.

    echo-memory index build        # after any restore, rollback or re-point

The suite found this the hard way: a test fixture that reset the database
between tests but not the index root reproduced exactly this failure, and six
tests broke in ways that looked like unrelated bugs — as-of reads, cross-scope
authorisation, channel attribution.

## The ceiling

A flat scan is O(n) with a small constant, not zero. Measured in numpy at 384
dimensions:

| scope | scan |
|---|---|
| 1,000 | 7 µs |
| 10,000 | 141 µs |
| 132,000 | 1.9 ms |
| 1,000,000 | 13.8 ms |

Somewhere around 200,000 vectors in a *single* scope the scan stops being free
against a query budget measured in milliseconds. `search` raises past
`max_scan` rather than slowing down quietly, because a scope that large is a
tenancy design problem arriving disguised as a latency one. The answer there is
a finer partition, not an approximate index.

---

## Settings

| variable | default | effect |
|---|---|---|
| `ECHO_MEMORY_INDEX` | unset (off) | reads consult Echo Index |
| `ECHO_MEMORY_INDEX_ROOT` | `$XDG_STATE_HOME/echo-memory/index`, else `~/.local/state/echo-memory/index` | where segments live |
| `ECHO_MEMORY_INDEX_STALE_FRACTION` | `0.10` | drift before a write rebuilds |

Segments are machine-local derived data whose size tracks the store, which is
why the root defaults under the state directory rather than beside the code.

Every file and directory under the root is created **owner-only** (`0600` /
`0700`), and an existing directory is tightened rather than left as it was. A
segment is a verbatim projection of your facts, and the self-hosted
proposition is that memory stays on your machine - "on your machine and
legible to every account on it" is not the same promise. It was the second one
until 2026-12-03: `open()` creates at `0666` and defers to the umask, so an
800 KB segment landed as `-rw-r--r--`.

---

## Verifying it before trusting it

Segments built with the flag **off** are verifiable but inert. That is the
intended way to adopt this: build them, compare the two engines against real
traffic, and only then switch reads over. `index status` says out loud when
reads are not using the index, so a healthy-looking page cannot be mistaken for
a live one.

The parity suite is `tests/integration/test_echo_index_parity.py`,
`test_echo_index_delta.py` and `test_query_memory_through_index.py`. Against
the author's live store, **195 of 195 queries returned identical results**
across the three real scopes, with the SQL arm running at `relaxed_order` and
`ef_search=200` — pgvector's most accurate configuration, because a parity
test you can pass by weakening the other side is not one.

`echo-memory index verify` runs that comparison against *your* store, for the
reason above: every number here is the author's data, and retrieval
correctness depends on the corpus.

### It is not faster end to end yet, and that matters

The search is 100x faster. The read path is not. Profiled on the live store,
per query against a 1,082-fact scope:

| | |
|---|---|
| `search()` on an open segment | **0.023 ms** |
| open + memory-map the segment | 0.089 ms |
| suppressions query | 0.297 ms |
| **additions query** | **1.164 ms** |
| **the whole read path** | **2.487 ms** |

End to end that lands at 3.0–3.6 ms against the SQL path's 2.2–3.1 ms — a
wash, or slightly worse. The arithmetic stopped being the cost and the
staleness patch became it.

The fix is not a faster delta query, it is not running one. A read only needs
the delta if the scope has changed since the watermark, and most reads follow
no write at all. What blocks that today is that there is no *complete* cheap
signal for "this scope has changed": `group_state.write_episode_count` is
incremented by `write_episode` alone, while `merge`, `erasure` and the
importer all mutate facts without touching it. Keying the fast path on an
incomplete signal would mean serving erased facts indefinitely, which is the
precise failure this project keeps finding, so it is not done.

Two routes close it, and both are real work rather than tuning: a scope
version bumped by every path that mutates a fact, or delta queries that read
the relational `graph_edge` table and its indexes instead of joining through
AGE. Until one of them lands, Echo Index buys exactness and a defect class
removed — not latency.

Note that no test in `echo-mem-cloud` can see a retrieval regression: embedding
is stubbed throughout that suite. These engine tests are the entire safety net.
