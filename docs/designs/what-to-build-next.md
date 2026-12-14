# What to build next, and the evidence behind it

Fourth revision, 2026-12-14. A second-round audit of the third revision found
seven further errors, all corrected here; the largest is a limit on
supersession that the cited paper states and the third revision left out
(section 3.2). The second revision was put through five
independent reviews (citations against primary sources, measurements against
raw logs, design against the code, strategy against the goal, and coverage
against two days of discussion). They found 3 wrong citations, 9 overstated
ones, a misquoted line of our own source, and a central argument its own data
did not support. This revision keeps only what survived.

**Every claim below carries one of three labels.** MEASURED: produced by a
command against this repository, reproducible. CITED: read from the primary
source, with its setting stated. PROJECTION: a judgement, with what would
confirm or kill it. Nothing unlabelled should be relied on.

---

## 1. What echo-mem is, and what we want it to be

**Is.** A memory for AI agents in which a fact is an edge between two
entities, stored in Postgres, written with zero model calls on the server
because the calling agent supplies the structure. Every fact records who
wrote it and when it was true.

**Want.** The memory an agent can trust when the world changes, at the lowest
reported cost, with a number on every public board that we produced under the
board's own protocol.

**The honest statement of the goal.** "Best on every benchmark" is not
attainable in one quarter and this plan does not pretend otherwise
(PROJECTION, from the strategy review). Leaders on the mainstream QA boards
report scores of about 90 and above, by the strategy review's survey of
published leaderboards; that figure is unsourced here and is checked when the
judged baseline (#273) records the board's own rows. What is attainable in order of
probability: lead the boards that score behaviour when facts change, be
credibly placed on the mainstream boards with the extraction cost reported,
and hold the lowest stated cost. The plan is sequenced so each step produces a
number that says whether to continue.

---

## 2. What is true about the system today

**On LoCoMo as we ingest it, retrieval is BM25 alone.** MEASURED over all
1,982 questions: the vector list is non-empty on 208 of them (10.5%), with
mean length 0.2 against 49.7 for the lexical list, and 98.0% of top-10 facts
are lexical-only (93.6% to 99.8% across the ten conversations). The adaptive
cosine floor sits at 0.645-0.755 on these scopes; the function's docstring
records 0.408-0.431 on the author's store. This is a property of this corpus
and its floor, not of the engine.

Consequences, all MEASURED:

- **A sweep of RRF's `k` is a null result.** With one populated list there is
  nothing to fuse: `k=2` against `k=60` changes 26 of 1,982 result lists.
- **Raising the per-channel cap does not change the head** because it is one
  BM25 list being extended: recall@30 and recall@50 are identical from
  `LIST_DEPTH` 50 to 400. recall@100 rises 0.7659 to 0.8068; 488 questions
  still have recall@100 below 1, 284 of them at zero. Whether it would rise
  past 100 is not measured: `MAX_TOP_K = 100` caps the request.
- **The floor and `k` interact.** MEASURED on LoCoMo only (1,982 questions,
  `top_k` 30, single runs, no intervals):

  | floor | k | recall@1 | recall@10 | recall@30 | hit@10 |
  |---|---|---|---|---|---|
  | adaptive | 60 | **0.3388** | 0.6416 | 0.7253 | 0.6988 |
  | 0.0 | 60 | 0.2446 | 0.5808 | 0.7802 | 0.6387 |
  | 0.0 | 20 | 0.2494 | 0.6308 | 0.7820 | 0.6867 |
  | 0.0 | 10 | 0.2526 | 0.6628 | 0.7821 | 0.7230 |
  | 0.0 | 5 | 0.2552 | 0.6711 | 0.7833 | 0.7311 |
  | 0.0 | 1 | 0.2576 | **0.6730** | **0.7834** | **0.7331** |
  | 0.5 | 5 | 0.2453 | 0.6502 | 0.7465 | 0.7064 |
  | 0.5 | 1 | 0.2458 | 0.6535 | 0.7460 | 0.7104 |

  Dense-only at floor 0: 0.1680 / 0.4580 / 0.6183 / 0.5121. **Every floor-0
  cell loses 8 to 9 points at rank 1, and no value of `k` buys it back.** The
  adaptive floor exists as a noise filter, and on this corpus it is the only
  configuration that keeps rank 1. These floors (0.645-0.755) are not the
  0.408-0.431 the function's docstring records for another store, so none of
  this sets a shipping default: see section 3.4.
- **The ingest leaves a star**: 5,882 of 5,902 nodes at degree 1 under one
  relation type, and `query_memory` never consults the graph segment anyway
  (`graph_reader` is imported only by `retrieval/causality.py`).

So LoCoMo, as ingested one fact per turn, licenses no conclusion about fusion,
the graph, an embedder, or a reranker on agent-written facts.

**Full recall is worse than the number we publish.** MEASURED: all gold turns
inside the top 10 is 0.593 overall and 0.142 on multihop, against recall@10
of 0.642 and 0.361. Multihop questions carry 3.13 gold turns on average.

**There is no judged end-to-end number at all.** Every figure we hold is
retrieval. The OmniMemEval adapter exists only in two unmerged pull requests:
#247 is the adapter, #248 the ingest that builds a real graph. Neither has
run.

**A changed value does not supersede.** MEASURED: after "Alice works at Acme"
then "Alice now works at Globex", both edges are live and `superseded` is
empty. The identity key is `(group_id, source, target, relation_type)`
(`write_episode.py:339`), so a new value is a new key.

**Machinery that exists and is not in service.**

| | state | note |
|---|---|---|
| `fact_attestation` | 19 digests over 2,001 facts (MEASURED earlier on the live store; not re-verified in review) | `write_episode.py:934` already calls `attest()`; a stale deployment is the likely cause |
| `fact_verification`, 6 states | 0 rows | off by default because "every existing store has no verification rows at all, so turning these on by default would change nothing for anybody except by adding two queries per read" (`query_memory.py:874-879`) |
| `evidence`, 6 kinds | 0 rows | nothing writes one when a tool result passes through |
| Echo Graph segment | hit rate UNMEASURED | every write bumps the epoch and `_open` requires equality; rebuilds follow the vector index's drift trigger. An estimate of about one read in a hundred assumes uniform interleaving and has not been measured |

---

## 3. The levers, in the order the evidence supports

### 3.1 A judged baseline, first

Run OmniMemEval's fixed protocol (one answer model, one grader for every
backend) in two rows: raw-turn ingest with zero model calls anywhere, and
agent-extracted ingest with the extractor named and its tokens priced. Until
this exists, the order of everything below is a guess.

The second row does not break the write-cost property: the harness plays the
calling agent. It does mean the extraction bill is reported beside the score.

### 3.2 Supersession keyed at write

CITED, arXiv 2610.10265, Table 14, metric "clean retrieval" (the current value
present with no stale or wrong-person value), templated benchmark:

| arm | depth 0 | depth 1 | depth 4 |
|---|---|---|---|
| keyed store | 0.878 | 0.867 | 0.902 |
| BM25 over the same keyed store | 0.857 | 0.878 | 0.910 |
| BM25, old values never retired | 0.983 | 0.000 | 0.000 |

Validity in that paper comes only from the keyed commit rule, so the finding
is that **retiring the old value at write produces the result, and a keyed
retriever on top adds about 0.004**. Our changed-value behaviour is the third
row. Two details of that table: the second row also supplies participant
names to query and fact text (0.774 without them), and the paper's own keyless
store, which is not a row above, reweights to 0.603 against 0.877 keyed on a
mix where 70% of facts are never revised.

**The limit that decides whether this works for us**, same paper (abstract
and section 7.4): on LongMemEval with keys assigned to open-domain text by
7B-class models, **merge recall never exceeds 0.062 and stale exposure stays
at 0.594-0.719** (n = 32). Keys that are not reused do not supersede anything.
Our relation names are free text written by a calling model, so a cardinality
declared on `employed_by` does nothing when the next write says `works_at`.
Before building on supersession, measure how often agent-written relation
names for the same slot are actually reused (#298). If reuse is low, the work
is a relation vocabulary or alias table before it is a supersession rule.

**The caveat that shapes the design**, same paper, Table 10: keys assigned by a
rule (precision 1.000) give clean retrieval 0.781 with 0.047 of current values
lost; keys assigned by four models (precision 0.926-0.990) give 0.560-0.644
with 0.275-0.342 lost. "The precision of slot assignment matters more than
revision recall." Our keys come from a calling model writing free-text
relation names, which is nearer the second row unless the design forces
precision.

Design, after review against the code:

- Cardinality is declared **per relation per scope** in a table, not per
  write. A conflicting declaration is refused by name. Symmetric relations are
  not eligible. Default is multi-valued. PROJECTION that this default is
  right: supported only by analogy (VALIDITYMEM-530 studies dropping from
  context, and finds false-drop worse than false-keep).
- Declaring `single` is refused while any subject holds more than one live
  value; the conflicts are returned.
- Supersession compares **valid time**, not arrival order. A backfilled older
  fact is inserted already closed; it must not retire a newer one
  (`write_episode.py:850,883`).
- All matching incumbents are retired in a defined order; `_find_active_edge`
  is `LIMIT 1` with no `ORDER BY` today.
- The start-node index is `graph_edge_start_idx`, migration 0039.
- Known and stated: last-writer-wins; an entity-resolution error under
  `single` retires the right node's value where today it adds a stray fact; a
  narrowing ("Boston" then "Back Bay") is treated as a replacement.

Retraction is a separate operation addressed by fact id, with the window
closed at `max(instant, t_valid + 1)` and an audit row.

**Staleness of dependents is a read-time annotation, not a write.** Causal
hints sit on entity-to-entity edges, so there is no fact-to-fact dependency to
walk, a stored `stale` row would overwrite `rejected`, and `stale` already
means a lapsed verification. Instead, for the facts being returned, one query
asks whether a hinted edge leads in one hop to a fact retired after this one
was written, and annotates `upstream_retired`. Whether this fires on real
stores is UNMEASURED: causal language was earlier measured at 0.0% of one
customer's facts.

### 3.3 What reaches the reader

CITED, RENDER (arXiv 2608.23568; 500 LongMemEval questions, 9 models): a
packet carrying only a pointer to the answer scores 0.0-0.6%; writing the
resolved value into the body lifts six of the nine models to 15-25% (the other
three stay at 0.0%); deployed-style templates
spread 24.6-48.8 points per model; at a matched ~800-word budget a resolved
packet beats recency-truncated raw dialogue by 42.4-72.6 points. Three models
score 0% on formal ledger packets and 45.4-53.4% on the same facts as
natural-language entries; the paper does not identify why.

We return fact text, so we are past the pointer cliff. PROJECTION: a
deterministic packet (one natural-language sentence per subject and relation
with the current value and date; superseded values on one labelled line;
conflicts resolved in SQL; packed greedily to a token budget) is worth +5 to
+15 judged points. That figure is a reviewer's guess; the paper's baseline is
weaker than retrieved top-k. It costs zero model calls. Measure it on the
judged baseline before and after.

### 3.4 Ranking

- **Decide floor and `k` on agent-written facts, not on LoCoMo.** The section 2
  table is LoCoMo-only, where the floors differ from the store the function
  was calibrated on. On LoCoMo the decision rule in #263 already rejects every
  floor-0 cell, because each loses 8-9 points at rank 1. Repeat the crossing on
  the extracted ingest before changing a default.
- **A reranker is an experiment with a weak prior, not a forecast.** The
  reorder headroom is real (MEASURED: recall@10 0.6416 against 0.8068 at 100,
  a lower bound; multihop 0.3607 against 0.6047, the largest of any
  category). But CITED evidence is mixed: the one identifiable oracle-capture
  study (arXiv 2509.14749, cross-lingual retrieval) reports no capture ratio;
  derived from its Tables 2-3, a GPT-4.1 listwise reranker captures 28-46%.
  SPRIG (arXiv 2602.23372, Table 5) has a TinyBERT rerank of RRF at R@10 0.846
  against 0.851 for RRF alone on HotpotQA, and 0.701 against 0.697 on 2Wiki. The earlier "+5.0"
  is withdrawn.
- If built, it reranks the content candidates before advisory lists are
  fused (the existing cosine rerank at `query_memory.py:1736` sits after
  them), exposes `rerank_score`, has a time budget that falls back to fused
  order, and is gated on measured memory and p95 on the production box. The
  prompt-hook path is lexical-only and will not benefit.
- **Sub-queries from the calling agent** for questions needing several facts.
  CITED: IRCoT (arXiv 2212.10509) gains 11-23 recall points with GPT-3 and
  3.5-14 with Flan-T5-XXL, at up to 8 model calls per question on the server.
  Done by the caller it costs us nothing; the quality of the decomposition is
  the risk.

### 3.5 The graph

CITED: SPRIG, HotpotQA R@10: PPR fused into RRF 0.782, RRF alone 0.851, RRF
output as the PPR seed set 0.867. HippoRAG (arXiv 2405.14831, Table 5): seeds
plus neighbours 42.2 R@2, seeds alone 50.7, PPR 57.4. HippoRAG 2 links
synonyms at cosine 0.8 with no model call.

Before any of that: measure the segment hit rate, and serve the graph through
a base segment plus an in-memory overlay of edges added or retired since,
rebuilding on drift. A rebuild per write reads the whole scope
(`graph_build.py:164-200`) and can publish an older snapshot last
(`csr.py:1259-1286`). Responses say `graph: used | overlay | absent`.

PROJECTION: single-digit gains, measured only on an ingest that has a graph
(PR #248).

---

## 4. The scoreboard

Bars are CITED; probabilities are a reviewer's PROJECTION and are here so they
can be checked against outcomes. The second-round audit removed the
probabilities for the temporal boards: they assumed keys get reused, which the
cited paper shows they mostly are not on open-domain text.

| board | protocol | bar to beat | P(lead) |
|---|---|---|---|
| HaluMem update task, Medium | official, top 10, GPT-4o judge; extractor named | MemOS 62.11 (Zep 47.28, Mem0 25.50) | unknown until #298 measures key reuse |
| StaleBench | as published, anchor-free cur@1, n=150 | ERASE 0.733 among systems; the paper's own rungs reach 0.920 (symmetric key) and 0.887 (overwrite oracle); Graphiti 0.180 / 0.640, older Mem0 0.653 | unknown until #298 |
| STALE | GPT-4o-mini reader, paper's judge | LightMem 17.8; CUP-Mem 68.0 | unknown: it scores implicit conflict and premise resistance, which same-key supersession does not address |
| OmniMemEval LoCoMo and LongMemEval | fixed answerer and grader | above Mem0, Zep and Supermemory (55%); table lead (10%) | see left |
| DolphinBench (written by Mem0, which tops two of its three groups; deferred, #277) | full 600 tasks, extraction and embedding compute reported | lowest total cost at >= 70% | 35% |
| LongMemEval, BEAM judged | via OmniMemEval | report, no lead claimed | - |

Run and report the comparison we would rather avoid: naive RAG and plain BM25
on the same data, on a static set and on an evolving one. Memory Tax (arXiv
2610.34073) found 9 of 99 cells positive against two-round RAG on static
histories; MemDerive (arXiv 2610.25373) has memory systems at 30.41-48.30%
against BM25 at 58.28% on derived-state queries, and Mem0 ahead of BM25 on
LongMemEval in the same paper.

LifecycleBench (arXiv 2609.10413) is built by the authors of the system that
tops it and is unreleased. Ask; do not plan on it. MemConflict has no licence.

---

## 5. Claims

**Cost.** PROJECTION: $38/month is the hosted machine's bill and 18.9 turns/s
was measured by the LoCoMo harness on a development machine, so $0.78 per
million facts written mixes two machines and is not published until the rate
is measured on the billed host (#270). About $0.16-0.20 per million retained
per month at 384 dimensions is arithmetic on vector size and a storage price,
not a measurement. Embedding CPU-seconds per fact is UNMEASURED and is
the marginal cost. Publish write and retention separately, with the caveats
(duty cycle, one worker, one corpus, and that extraction is paid by the
caller).

**Security.** Self-hosted, to be proved by a test before it is said: "echo-mem
runs inside your Postgres; we have no network path to your facts." Hosted, not
yet true: "We can read your facts; we cannot change them without you being
able to prove it" - needs attestation on every write, a key id per link, and
the chain head published outside the database.

**Inversion.** CITED, vec2text (arXiv 2310.06816): on one encoder, exact
recovery is 60.9% at 32 tokens and 8.0% at 81; a different encoder reaches
92.0% at 32. ZSInvert (arXiv 2504.00147) needs no per-encoder training. No
result exists for a 384-dimension encoder. Our facts are 10-40 tokens. We
treat a stored vector as equivalent to its text.

---

## 6. Not doing, with the reason

| idea | reason | label |
|---|---|---|
| A thin-recall verdict | best signal AUC 0.552; best threshold catches 7.5% of misses | MEASURED |
| Graph rebuild on every write | O(edges) per write; unsafe with two writers | design review |
| Writing `stale` rows along causal edges | no fact-to-fact edge; un-rejects facts | design review |
| Server-side extraction | breaks the write-cost property; throughput figures not re-sourced | PROJECTION |
| Searchable encryption | order-preserving encryption, one family of it, recovers 99% of first names (eprint 2016/895); the decision rests on the self-hosted claim (section 5), not on this attack alone | CITED |
| A document file format | documents are a source to extract from, not a second corpus | decision |
| Truncating or swapping the embedder | deferred until embedding CPU-seconds is measured | deferred |

---

## 7. Order

0. Production version check. Merge #247 and #248, then the judged baseline,
   two rows. BM25-only and dense-only rows. Full recall in the harness.
   Measure relation-name reuse on agent-written facts (#298).
1. Supersession: cardinality table, valid-time rule, retraction, read-time
   `upstream_retired`, scoped by what #298 finds. HaluMem before and after;
   then StaleBench; STALE only after a pilot shows same-key supersession moves
   it.
2. Context packet, measured on the judged baseline.
3. Floor and `k` on the extracted ingest. Sub-queries; reranker experiment;
   graph overlay and hit rate; PPR on a graph-bearing ingest.

The following are product and hygiene work that earns no benchmark points.
They are tracked so they are not lost, and are not justified by sections 2-4:
attestation and evidence (dormant machinery, section 2), the erasure
reconciler, key ids and published heads (the hosted claim, section 5), TLS,
segment keys, the cost page, and plain-Postgres stages C and H with the
migration squash.

## 8. Rule

A result is recorded in `docs/BENCHMARKS.md` whether or not it meets its
target, with the command, the interval, and the label. A PROJECTION in this
document is replaced by its measurement or deleted.
