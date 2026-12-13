# What to build next, and the measurements behind it

Written 2026-12-13 from a literature sweep across seven areas and a set of
measurements against this repository's own store. Every number is either
quoted from a paper with its identifier, or measured and reproducible by the
command beside it. Projections carry their band.

Three conclusions, in order of how much they change what we do.

1. **Most of the machinery we would build is already built and not running.**
   Four separate pieces, all correct, all shipped, none in service.
2. **Three retrieval symptoms are one root cause**, so the work is one change
   rather than three.
3. **Supersession does not fire on a changed value**, which is a live defect,
   and the measured cost of that is larger than anything else on this page.

---

## 1. Built, correct, and not running

| machinery | state | why it is off |
|---|---|---|
| `fact_attestation` | **19 digests over 2,001 facts** | stale deployment; `write_episode.py:934` already calls `attest()` |
| `fact_verification` (6 states, evidence ids, expiry) | **0 rows** | `query_memory.py:876`: "existing store has no verification rows at all, so turning these on by default would change every read" |
| `evidence` (test_run, human_correction, deployment, metric) | **0 rows** | nothing writes at the point a tool result passes through |
| Echo Graph CSR | **serves ~1% of reads** | `graph_reader._open`: "the CSR was consulted 94 times across its own trace tests and served 0" |

This is the largest theme in everything measured today and it is cheap work.
Each item is a correctness interlock that cannot release itself: verification
is off because the table is empty, and the table is empty because nothing
writes to it.

**The graph one is a gate, not a caveat.** Every write calls
`bump_epoch`, and `graph_reader._open` tests the epoch for exact equality, so
one write invalidates the scope's CSR until a rebuild. Rebuilds are slaved to
the *vector* index trigger (`STALE_FRACTION = 0.10`, `MIN_REBUILD_DRIFT = 8`),
which at ~1,020 facts is a rebuild every ~102 writes. `AUTO_BUILD_MAX = 5000`
means a 129k-fact scope never gets a first segment at all.

For causality this is invisible but harmless, because SQL is an exact
fallback. **For PPR there is no fallback worth writing**, so the graph
contribution would silently vanish and return a plausible graph-free answer.
Decoupling the graph rebuild cadence from the index cadence comes before any
graph retrieval work. A graph rebuild is two SQL reads, a lexsort and a
segment write, with no embeddings.

---

## 2. One root cause behind three retrieval symptoms

**Symptom A - the candidate cap.** `LIST_DEPTH` from 50 to 400, four full
1,982-question passes:

```
LIST_DEPTH  recall@10  recall@30  recall@50  recall@100   hit@10     MRR  secs
        50     0.6416     0.7253     0.7654      0.7659   0.6988  0.4843    74
       100     0.6411     0.7253     0.7654      0.8068   0.6983  0.4847    79
       200     0.6400     0.7253     0.7654      0.8068   0.6973  0.4840    88
       400     0.6400     0.7253     0.7654      0.8068   0.6973  0.4839   105
```

recall@30 and recall@50 are bit-identical across an 8x pool increase, while
recall@100 rises 0.7659 to 0.8068. More gold turns are fetched; none reach the
head.

**Symptom B - the cosine floor.** Five passes:

```
floor      recall@1  recall@10  recall@30   hit@10     MRR
adaptive     0.3388     0.6416     0.7253   0.6988  0.4833
0.5          0.2437     0.6197     0.7474   0.6761  0.4061
0.35         0.2431     0.5908     0.7786   0.6493  0.4014
0.0          0.2446     0.5808     0.7802   0.6387  0.4015
```

Lowering the floor adds 5.5 points of deep recall and costs 6 points at
rank 10 and 9.4 at rank 1. **The floor is correct and this document previously
said otherwise.** Its value is that it removes a channel the ranker cannot
handle.

**Symptom C - the graph channel.** SPRIG (2602.23372) measured PPR fused into
RRF as a peer channel at R@10 0.782 against 0.851 for RRF alone, and 0.867
when RRF's output seeds PPR instead. `fusion.py`'s own docstring already
records the symptom: unweighted RRF gives every list's top slot the same value
"whoever produced it", and "it is the reason two separate attempts at graph
expansion both failed."

**The common cause.** Our fused pool averages **26.4 candidates** and `k=60`,
so the worst pool item carries 71% of the best one's weight: RRF is counting
channel votes with a rank tiebreak. Beitzel et al. (JASIST 2004) measured
same-system fusion as negative on all five TREC collections (−0.72% to
−9.53%) while the same algorithm over separate systems gained +2.91% to
+12.28%. Their mechanism: non-relevant documents move up ~20x more than
relevant ones, because effective components already rank relevant items high,
so agreement disproportionately promotes agreed-upon noise.

Measured here: the vector channel is populated on 7 of 120 queries, Jaccard
with lexical 0.029, and **98.7% of returned facts are lexical-only**.

So all three symptoms are the ranker, and in all three we compensate by
throwing candidates away. **The ranker is the single highest-leverage change
in retrieval**, and a reranker is the right instrument because a cross-encoder
does not vote - it re-reads the text, which is the only new information left
when channels agree. Beitzel is an argument *for* it.

**Sized honestly.** Oracle reordering of the deeper pool is recall@10 0.6416
to 0.8068, +16.5 points. Three papers measure oracle capture under an explicit
protocol at 15-45%, one titling the section "The Glass Ceiling of Reranking".
**Plan +5.0, band +2.5 to +7.4.** No GPU: at a 25 ms budget TinyBERT (4.4M)
scores nDCG@10 0.652 against MonoBERT-Large (335M) at 0.4316, and CPU vs GPU
at 50 ms costs 3%.

**Multihop is not in that prize.** With 2.59 gold turns per question, a single
query vector is asked to sit near 2.6 different facts. Those have to be
*generated* as candidates, not reordered. IRCoT buys +12 to +22 recall points
but costs up to 8 LLM calls per question - on the server. If the **calling
agent** decomposes, we pay nothing, which is the read-side mirror of our
write-side thesis.

---

## 3. Supersession, and the number that justifies it

Reproduced live:

```
employed_by  Alice -> Acme    t_invalid NULL  LIVE
employed_by  Alice -> Globex  t_invalid NULL  LIVE
```

The identity key is `(group_id, source, target, relation_type)`. The
literature keys on subject plus predicate and replaces the *value*; we put the
value in the key, so a new value is a new key and supersedes nothing.

**The cost, measured by revision depth** (2610.10265): keyless retrieval
scores 0.794 at depth 0, 0.233 at 1, 0.047 at 2, **0.023 at 4**. A keyed store
holds **0.867-0.902 across every depth**. This is not a few points. It is the
difference between collapsing and staying flat as facts get revised.

**The design.** Writer-declared cardinality; single-valued relations match on
`(group_id, start_id, relation_type)` and retire the incumbent. A SQL
predicate, zero model calls, and migration 0013 already indexes `start_id`
alongside `group_id`. The bi-temporal half is already correct:
`write_episode.py:881` clamps so a window cannot close before it opened.

**Default `multi`.** VALIDITYMEM-530, verbatim: "default to label-free
retention when such validation is unavailable." False-drop degrades
significantly more than false-keep, by paired intervention; the upside of
gating is 1.4 points against a ~40-point swing in the wrong regime. CUP-Mem
declares only 6 of 33 slots `single`. And defaulting `single` would silently
convert every existing relation in every live store into a superseding one.

**What declared cardinality does not reach**, stated now:

- **Propagated conflict** (STALE Type II): a change cascading to invalidate a
  belief about a different attribute, never mentioned in the utterance.
- **Retire without replace**: "Alice left Acme" writes no edge, so nothing
  fires. Needs an explicit retraction operation - still model-free.
- **Narrowing vs contradiction**: "Boston" then "Back Bay" is a refinement.
- **Last-writer-wins**: unconditional. Name it as a choice.

**Propagated conflict has an answer we already own.** `VALID_CAUSAL_HINTS`
(`caused_by`, `led_to`, `enabled_by`, `blocked_by`, `contradicts`) are
declared by the writer at write time and nothing propagates along them. That
declared dependency is exactly what a SQL predicate cannot infer, and
`fact_verification` already has a `stale` state to land in.

---

## 4. Where to compete, and what we can actually run

**Not LoCoMo retrieval rank.** Its standard metric is model-judged QA, there
is no canonical grader, and RENDER (2608.23568, 500 questions x 9 models,
31,500 judged items) measured **16 to 32 points of any published score as the
reader model** with retrieval held constant. No cross-vendor QA figure is
interpretable without its reader named.

**And our own LoCoMo numbers measure less than we thought.** The ingest builds
a star (5,882 of 5,902 nodes at degree 1, one relation type), the graph
segment serves ~1% of reads, and the vector channel contributes 1.3% of
returned facts. `recall@10 0.6416` is a BM25 number. Every conclusion drawn
from LoCoMo about embedders, graphs or fusion was drawn about components that
were not running. PR #248 exists to fix the ingest.

**The field is in worse shape than we are.** Memory Tax (2610.34073): 8 of 99
cells positive against naive RAG - "many memory systems underperform the naive
RAG despite substantially higher costs". MemDerive (2610.25373): memory
systems answer 30.41-48.30% against **BM25 at 58.28%**. StaleBench
(2611.19752) on deployed systems: **Mem0 2.0.11 at 0.120, Graphiti at 0.180**,
oracle 0.887.

**Run these, in this order:**

| board | why | status |
|---|---|---|
| **HaluMem** updating task | scores supersession directly, **no reader needed**, Zep 47.28% and Mem0 1.45% already on the board | public, adapter is an afternoon |
| **STALE** | before/after on the cardinality fix; ships CUP-Mem so the 68% system runs in the same harness | MIT, reader required, fixed to GPT-4o-mini, $10-150 |
| **LifecycleBench** | 516 questions over supersession, expiry, retraction; **vendor-neutral**; retrieval scored separately | **not released** - email the authors |

Two adapter requirements for HaluMem that decide whether the number is real:
**render retired facts visible but labelled**, because the judge's criterion is
literally that the original is "marked as outdated" and it can only see our
text, while default reads filter `t_invalid IS NULL`; and keep `top_k=10` for
comparability.

**Do not run Memory Tax's suite.** Adopt its benefit/tax framing and run it on
an evolving set. Their three benchmarks are static history, RAG's best regime,
and we would land negative in HippoRAG2's band.

---

## 5. The claims we can defend

**Cost.** $38/month and 18.9 writes/s give **$0.78 per million facts written**
at capacity, plus **$0.16-0.20 per million facts retained per month**. Publish
as three numbers - marginal, capacity-normalised, realised - and keep write
cost (flow) separate from retention (stock), which is the error DolphinBench
makes and which our own billing already avoids.

**Do not submit to DolphinBench as headline evidence.** It requires accuracy,
cost and latency and defines none of them, and a self-hosted system scores
$0.00 by construction. Posting our zero invites the one attack that lands:
"you moved the cost, you did not remove it." Cite it instead as proof the
market has started pricing memory and nobody has defined the unit. Naming our
embedding compute is what makes the structural $0 on API spend credible.

**Security, self-hosted** - true today: *"echo-mem runs inside your Postgres.
We have no network path to your facts, and you can confirm that from your own
egress logs."* Verified with tcpdump, not trust. Conditions: no configuration
path ships fact text to a hosted embedding API, and nothing phones home.

**Security, hosted** - not true yet, about a month away: *"We can read your
facts. What we cannot do is change them without you being able to prove it."*
Needs the chain running on every write, `key_id` per link so rotation does not
read as forgery, and the head published where the application cannot rewrite
it. Until then the honest claim is only "every fact records which agent wrote
it, enforced at write time."

**Inversion exposure is worse for us than for a RAG store, and we should say
so.** The published curve runs 92.0% exact at 32 tokens to 8.0% at ~81; our
facts are 10-40 tokens and a RAG chunk is 200-500. Value per recovery is also
higher, because one recovered fact is a complete decision. No inversion result
exists for a 384-dim encoder, so we claim no number - but ZSInvert (2504.00147)
needs no per-encoder training, so "our encoder is obscure" is not a defence.

---

## 6. What we are deliberately not doing

| idea | why not |
|---|---|
| **A thin-recall verdict** | No caller-visible signal separates hit from miss; best AUC 0.546, best threshold catches 7.5% of misses at 45% precision against a 30% base rate. Recorded in BENCHMARKS.md. |
| **Truncating embeddings** | BGE-m3 is not MRL-trained; and truncation saves storage, which is not our cost, while reducing embedding compute by nothing. |
| **Server-side extraction** | 2026 SOTA relation extraction is Micro-F1 25.6 and runs 1.11 docs/s on an L4 against our 18.9 writes/s on CPU. |
| **Searchable encryption** | OPE recovers 99% of first names; SSE leaks volume under weak assumptions; MongoDB's production SSE was broken through its own logs. |
| **A searchable document format** | Static documents are where zero-model-calls-at-write buys nothing. Documents belong as a *source* an agent extracts from. |
| **Static embedding models** | ~8x not 500x against MiniLM, storage saving negligible at 384d, for -9.5% relative retrieval. Measure line B first. |
| **Gaussian noise against inversion** | ZSInvert: "not an effective defense", and the level that works makes embeddings unusable. |
| **Confidential computing, Zanzibar-class authz** | CVM overhead is a hosting option not a security claim; `group_id` plus a grant table already expresses the model. |

---

## 7. Order of work

**Phase 0 - find out what is true in production.** Half a day, and it may
delete items below. The same staleness that explains 19 attestations over
2,001 facts may mean production lacks fixes already in `main`.

**Phase 1 - turn on what exists.** Deploy; backfill attestation; a guard that
fails when `unattested()` exceeds a small lag. Write `evidence` rows where
tool results already pass through, which releases the verification interlock.
Decouple the graph rebuild cadence and instrument the real hit rate.

**Phase 2 - supersession.** Writer-declared cardinality, default `multi`, an
explicit retraction operation, and invalidation propagated along declared
causal edges into `fact_verification.stale`. Then HaluMem, then STALE.

**Phase 3 - the ranker.** Deepen the pool and rerank it, measured as a pair,
with our own capture rate measured rather than inherited. Then agent-side
query decomposition for multihop.

**Phase 4 - the graph, only if Phase 1 says it is reachable.** Densify with
synonym edges at cosine >= 0.8 (cap 100 per node, surface-form filter,
undirected, weighted), then PPR seeded from the fused result rather than fused
as a channel. Expect single digits; HippoRAG2's LoCoMo edge over flat RAG is
+0.0245 and our path channel already measures +0.0378.

**Phase 5 - the claims.** int8 quantization (security, speed and storage at
once), per-segment-generation keys, `key_id`, published chain heads, `ssl`.

---

## 8. What stays true throughout

**Zero model calls at write.** Reranking and decomposition are read-time or
caller-side. Densification uses embeddings already computed. Cardinality and
causal edges are declared by the writer. The one thing that would break it -
server-side extraction - is killed in section 6 on its own numbers.

And the moat is not supersession, which MemStrata shows is a bolt-on. It is
that **the gating factor for every such system is extraction quality, and we
are the only design that does not need an extraction layer** - because the
calling agent already is one. MemStrata's own numbers make the point: ~97% on
structured code mutations, and **0.62 against advanced-RAG's 0.74 on free
prose**, where extraction is hard.
