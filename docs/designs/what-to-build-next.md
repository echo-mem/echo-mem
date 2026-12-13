# What to build next, and what the measurements say about it

Written 2026-12-13, after a literature sweep across six areas and a set of
measurements against this repository's own store. Every number here is either
quoted from a paper with its identifier, or measured and reproducible by the
command beside it. Where something is a projection it says so and carries its
band.

The short version: **the two largest wins available are correctness defects in
what already ships, not features that are missing.** One returns wrong answers
today. The other fetches the right facts and then discards them.

---

## 1. Supersession does not fire on a changed value

**This is a live defect, not a benchmark gap.**

Measured directly against a store:

```
write 1: {"edges_created": ["5883"], "superseded": [], "stored": true}
write 2: {"edges_created": ["5884"], "superseded": [], "stored": true}

employed_by  Alice -> Acme    t_invalid NULL  LIVE
employed_by  Alice -> Globex  t_invalid NULL  LIVE
```

After "Alice now works at Globex, she left Acme", both employers are live and
`superseded` is empty. A recall returns two contradictory answers with nothing
marking which is current.

**Why.** The identity key is `(group_id, source, target, relation_type)` -
stated in `write_episode.py`'s own docstring and enforced by
`graph_edge_active_uniq`. The literature keys on subject plus predicate and
replaces the *value*; we put the value in the key. So a new value is a new key
and supersedes nothing. What we have is deduplication of exact restatements,
which `_restates()` handles. There is no cardinality concept anywhere in the
source.

**What it costs on a public board.** STALE (arXiv 2605.06527) measures exactly
this: later evidence invalidating an earlier belief with no explicit negation.

| system | overall |
|---|---|
| Zep | 6.0% |
| mem-0 | 8.3% |
| A-mem | 5.1% |
| LiCoMemory | 7.6% |
| LightMem | 17.8% |
| CUP-Mem (write-time state consolidation) | **68.0%** |

The 6.0 vs 68.0 gap is at fixed backbone, and the paper's conclusion is that
explicit state adjudication belongs at write time. On this benchmark today we
would score with the single digits, not with the 68.

**The fix, and why it suits this architecture better than anyone else's.**
CUP-Mem's schema carries a per-slot cardinality, and deciding cardinality is
the part that normally needs a model - their adjudicator costs ~$0.37 per
instance, the second most expensive system they evaluated. But echo-mem's
whole thesis is that the calling agent supplies structure, because it is
mid-turn and already knows what it decided. An agent writing `employed_by`
knows it is single-valued.

So: let the writer declare cardinality, and for single-valued relations match
on `(group_id, start_id, relation_type)` ignoring `end_id`, retiring the
incumbent. That is a functional dependency and a SQL predicate. **Zero model
calls.** Migration 0013 already indexes `start_id` alongside `group_id`.

The bi-temporal half is already correct and does not change:
`write_episode.py:881` sets the incumbent's `t_invalid` to the new fact's
`valid_from`, clamped so a window cannot close before it opened. Only the
trigger key is wrong.

**What declared cardinality does not reach**, stated now so it is not
discovered later:

- **Propagated conflict.** STALE's Type II cascades through a dependency to
  invalidate a belief about a *different* attribute, with the utterance never
  mentioning it. No SQL predicate reaches across relation types on a
  dependency that was never stated.
- **Retire without replace.** "Alice left Acme" with no new employer writes no
  edge, so the key never fires. Needs an explicit retraction operation, which
  is still model-free and still in keeping with the thesis.
- **Narrowing vs contradiction.** "Boston" then "Back Bay" is a refinement, not
  a replacement. A cardinality key discards the coarser fact.
- **Last-writer-wins.** The predicate is unconditional. A newer observation
  always beats an older one, even when it should not. Name it as a choice.

Type I, the implied-new-value case, is the larger class and is in scope.

---

## 2. The fusion layer discards facts it has already fetched

Three independent lines land on the same component.

**Measured here.** Sweeping the per-channel candidate cap `LIST_DEPTH` from 50
to 400, four full 1,982-question passes:

```
LIST_DEPTH  recall@10  recall@30  recall@50  recall@100   hit@10     MRR  secs
        50     0.6416     0.7253     0.7654      0.7659   0.6988  0.4843    74
       100     0.6411     0.7253     0.7654      0.8068   0.6983  0.4847    79
       200     0.6400     0.7253     0.7654      0.8068   0.6973  0.4840    88
       400     0.6400     0.7253     0.7654      0.8068   0.6973  0.4839   105
```

recall@30 and recall@50 are bit-identical across an 8x pool increase. The
fused pool does grow - measured 26.4 items at depth 50, 38.9 at 100, 63.9 at
200 - so this is not channel redundancy. The head simply does not move.

The mechanism: RRF scores by rank alone and throws away how similar a
candidate actually was. A candidate found by one channel at depth *d*
contributes `1/(60+d)`; past *d* of about 60 that is under half a single
rank-1 hit, so only near-unanimity across channels can surface it, and our
channels are correlated.

**The number that matters** is not the depth gain. recall@10 is 0.6416 and
recall@50 is 0.7654: **12.4 points of relevant facts are already in the pool
and are not reaching the top 10.** That is 250x larger than anything depth
alone buys.

**Both fusion constants are untuned inherited defaults.** `k=60` traces to
Cormack, Clarke and Buettcher (SIGIR 2009), chosen in pilot experiments over
four TREC collections and never tuned during validation; the paper says the
optimum is flat. Those were top-1000 runs, so k was about 6% of list length.
Our pool is 26.4, so our k is about 230% of list length - at that scale the
worst pool item carries 71% of the best one's weight and RRF degenerates into
counting channel votes.

`fusion.py`'s own docstring says list depth "moves results far more" than k.
Measured at fixed ranker, list depth moves the top 50 not at all.

**Sized honestly.** Oracle reordering of the deeper pool takes recall@10 from
0.6416 to 0.8068, +16.5 points. That is the ceiling, not the forecast. Three
papers measure oracle capture under an explicit protocol
`(actual - first_stage) / (oracle - first_stage)`: 15% to 45%, and one titles
the section "The Glass Ceiling of Reranking". **Planning on 30% gives about
+5.0 recall@10, band +2.5 to +7.4.** No paper measures a plain cross-encoder
under that protocol, so our own capture rate would be our measurement to make.

**It needs no GPU.** Petrov et al. (arXiv 2403.20222) measure effectiveness
against a latency budget: at 25 ms, TinyBERT at 4.4M parameters scores nDCG@10
0.652 while MonoBERT-Large at 335M scores 0.4316. The small model wins by 51%
when both are held to the same budget, and CPU versus GPU at 50 ms costs 3%.

---

## 3. The graph is wired in the configuration measured as losing

SPRIG (arXiv 2602.23372) ran our comparison on HotpotQA: fusing personalised
PageRank scores into RRF as a peer channel scored R@10 0.782 against 0.851 for
RRF alone - the graph made it worse - while using RRF's output as the **seed
set** for PPR scored 0.867. Same graph, same algorithm. The only difference is
whether the graph is a channel in the fusion or a propagation layer over it.

We fuse. And `fusion.py`'s docstring already records the symptom without the
diagnosis: unweighted RRF gives every list's top slot the same value "whoever
produced it", and "it is the reason two separate attempts at graph expansion
both failed."

**One-hop expansion is actively harmful.** HippoRAG's own ablation (arXiv
2405.14831, Table 5) tests "R_q Nodes and Neighbors", which is our algorithm:
R@2 42.2 against 50.7 for seed nodes with no expansion at all, and 57.4 for
PPR. Their sentence: adding the neighbourhood without PPR performs worse than
only using the query nodes themselves. Our negative graph-hop result is
probably the algorithm, not only the degree-1 LoCoMo ingest.

**Density is manufacturable at zero model cost.** HippoRAG 2's MuSiQue graph
has 96,944 nodes and 1,399,367 edges, mean degree about 28.9. Only 140,830 of
those edges come from LLM extraction; **1,125,951 are synonym edges** at
embedding cosine >= 0.8, and 132,586 are structural context edges. Extraction
alone gives mean degree about 2.9, which is close to our 1.76.

Read from their source rather than the paper: same encoder as retrieval (one
extra vector per distinct entity, 1,083 for us), threshold 0.8, ANN fetch
depth 2047, a hard cap of 100 synonym edges per node, a surface-form filter
dropping entities with two or fewer alphanumeric characters, and
**undirected** - the PPR call hardcodes `directed=False`, so fact direction is
for the reader, not the walker. Edges are weighted in the transition matrix.

**Calibrate the prize.** HippoRAG2 on LoCoMo beats flat RAG on multi-session
by +0.0245. Our existing path channel already measures +0.0378 multihop MRR.
A correct graph layer is worth single digits on conversational memory,
concentrated in deep fact-retrieval cases. This is not a twenty-point lever.

**There is already a contributor PR for this.** #237 from `flaviomartil` adds
309 lines of PPR plus 442 lines of tests. It adds PPR as a fusion channel,
which is the losing configuration - through no fault of theirs, since it is
the integration point our codebase invites. The algorithm and its tests are
likely reusable almost as-is with the wiring changed. Only `CHANGELOG.md`
conflicts.

---

## 4. Where to compete

**Not LoCoMo retrieval rank.** The standard metric there is model-judged QA,
not retrieval, so every headline number we would be compared against is a
different measurement. There is no canonical grader. Published numbers use
different denominators and question subsets, and at least one vendor has
publicly corrected its own figure downward.

Worse, the numeric `category` IDs in `locomo10.json` do not match the paper's
prose ordering - the official eval code prints them as `[4, 1, 2, 3, 5]` - so
papers mislabel categories and compare different things under one name. Our
own mapping is worth auditing against that.

**Compete on temporal correctness**, where every shipped system currently
fails and our architecture is the one the literature recommends.

| board | why it fits | status |
|---|---|---|
| **STALE** (2605.06527) | measures exactly the defect in section 1; every shipped system in single digits | runnable? to confirm |
| **LifecycleBench** (2609.10413) | 516 questions, 9 categories covering supersession, expiry and retraction; **no vendor affiliation**; retrieval scored separately from generation, so our zero-reader design is scorable | **artifacts not released yet** - "available upon publication". Email the authors. |
| **HaluMem** (2511.03506) | operation-level update metrics: update accuracy, hallucination rate, omission rate | Zep 47.28%, Mem0 collapses to 1.45% on Long |

LifecycleBench's staleness metric needs no judge and no reader: does the top-5
contain an edge the ground truth marks superseded, expired, retracted or
shadowed. That is a metadata lookup. Its pass metric needs a judge over the
top-10 but **no generated answer**.

Note its composition before quoting a headline: AV3, the largest single
category at 94 questions, is distractor robustness rather than lifecycle. The
pure supersession/expiry/retraction core is AV1+AV2+AV7+AV9 = 230 of 516.

**On the vendor-capture problem.** OmniMemEval is run by MemTensor, who ship
MemOS and rank it on their own board, undisclosed. DolphinBench is authored by
Mem0. Both are still useful - OmniMemEval is the only cross-vendor board with
a fixed protocol (answer model `gpt-4.1-mini`, judge `gpt-4o-mini`, same model
for every backend), and DolphinBench is the first board to score **total
dollar cost and median latency**, which is our axis. Cite them with the
affiliation stated.

---

## 5. What we are deliberately not doing

Each of these was investigated and killed by evidence, so they do not get
re-proposed in three months.

| idea | why not |
|---|---|
| **A `coverage` / "thin recall" verdict** | No caller-visible signal separates hit from miss. Best AUC 0.546; best threshold flags 100 of 1,982 queries, 45% of them real misses against a 30% base rate, catching 7.5% of misses. Channel agreement points the *wrong way*. Shipping it would be a confident label over noise. `returned < asked_for` is a fact about the store rather than a prediction and remains fine. |
| **Truncating BGE-m3 embeddings** | Matryoshka truncation only holds on MRL-trained models and BGE-m3 is not one: NDCG@10 0.4885 at 768d to 0.4316 at 256d to 0.3536 at 128d. And it saves storage, which is not our cost, while reducing embedding compute by nothing. |
| **Server-side extraction fallback** | 2026 SOTA relation extraction is Micro-F1 25.6 average, beating GPT-5-mini's 22.1, and runs 1.11 docs/s on an L4 GPU against our 18.9 writes/s on CPU. A 17x throughput regression plus a GPU. Pushing extraction to the agent is the only configuration that works. |
| **Searchable encryption** | OPE/ORE recovers 99% of first names and 97% of last names. SSE leaks access, search and volume patterns, with purely volumetric attacks under weak assumptions. MongoDB Queryable Encryption, the best-resourced production SSE, was broken through its own logs. ORAM's floor is an order of magnitude of bandwidth. The honest story is self-hosting: we do not hold the data. |
| **A searchable document file format** | Solves static documents, where zero-model-calls-at-write buys nothing. Competes with every RAG vendor without our differentiator, and contradicts the boundary that echo-mem is for decisions rather than code or document state. Documents belong as a *source* an agent extracts from, not a second corpus. |
| **RaBitQ certified top-k** | Measured 4.3x looser than theory, prunes only 52%. |

---

## 6. Order of work

Sequenced so each step is independently shippable and each later step depends
on an earlier one having been measured, not assumed.

**1. Supersession keyed on cardinality.** The only item that fixes wrong
answers rather than missing ones. Writer-declared cardinality, `(group_id,
start_id, relation_type)` match for single-valued relations, an explicit
retraction operation for retire-without-replace, and a default of multi so a
missing declaration preserves today's behaviour rather than silently deleting
facts. Zero model calls. Unblocks every board in section 4.

**2. Land the two unpublished findings in `docs/BENCHMARKS.md`.** The
coverage-calibration negative result and the LoCoMo star-graph finding. Both
are measured, neither is in the repository, and both are already being quoted
in public. A finding that exists only in a Reddit reply is not a record.

**3. Deepen the candidate pool and rerank it.** In that order and measured as
a pair, because deepening alone moves nothing. `LIST_DEPTH` to 100 costs 7% of
query time and raises reachable recall from 0.7659 to 0.8068. Then a shallow
cross-encoder on CPU. Expect +5.0 recall@10, band +2.5 to +7.4. Measure our
own capture rate rather than inheriting 30% from other corpora.

**4. Densify the graph, then make it a propagation layer.** Synonym edges at
cosine >= 0.8 with a per-node cap of 100 and the surface-form filter, built
from the embeddings we already compute, maintained incrementally on write.
Then PPR seeded from the fused result rather than fused as a channel, reusing
#237's implementation with the integration point changed. Expect single digits
and say so in advance.

**5. Run the temporal boards.** STALE and HaluMem if runnable; email
LifecycleBench's authors now, since a preprint under review is the most likely
artifact in this landscape to be shared on request, and we would be asking as
a system they did not evaluate.

**6. Finish stages C and H of `PLAIN_POSTGRES.md`.** C takes entity resolution
off the pgvector operator at `resolution.py:243`. H drops the `vector`
extension entirely, storing embeddings as raw bytes, after which echo-mem
needs no extension and runs on any Postgres. H also makes the published
database image unnecessary, which resolves the registry question rather than
patching it.

**7. Attestation, which is a deploy rather than a build.**
`write_episode.py:934` already calls `attest()` for every edge inside the
transaction; 19 digests over 2,001 facts is a stale deployment. SHA-256 over a
fact body costs 0.3 microseconds, about 600x less than one database round
trip, so the cryptography is free and all the cost is round trips: unbatched
that is about 45% of a 24 ms write on a ten-fact episode, batched it is about
1 ms flat. Then publish signed chain heads outside the database, which is what
converts "nobody tampered" from a policy claim into a proof, and add a guard
that fails when the unattested count exceeds a small lag - the defect is
silence, and only a guard asserting the bad state is absent would have caught
it.

---

## 7. What stays true throughout

**Zero model calls at write.** Every item above preserves it. Reranking and
any query-side expansion are read-time. Densification uses embeddings already
computed. Cardinality is declared by the writer, not inferred by the server.
The one thing that would break it - server-side extraction - is killed in
section 5 on its own numbers.

This is the property nothing else in the field has, it is measured at 18.9
writes per second against Zep's 0.17, and it is the reason to say no to
anything in this document that would cost it.
