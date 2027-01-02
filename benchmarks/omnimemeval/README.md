# OmniMemEval adapter

[OmniMemEval](https://github.com/MemTensor/OmniMemEval) is the only harness that
runs memory backends through one answerer and one grader, so it is the only
place a reader can compare us with Mem0, Zep, Supermemory, Letta, Cognee and a
dozen others without reconciling four protocols first. Nineteen systems are in
its table. We are not, and that is the gap this directory exists to close.

`echomem_client.py` is the adapter. It lives here rather than only in a fork so
that it is reviewed with the engine it calls, and so a change to
`write_episode` or `query_memory` breaks something a reader of this repo can
see.

## Applying it

The harness loads backends from its own tree, so the adapter has to be copied
in and registered:

```sh
git clone https://github.com/MemTensor/OmniMemEval.git
cp benchmarks/omnimemeval/echomem_client.py OmniMemEval/scripts/client_factory/
```

Then two one-line edits inside the clone:

- `scripts/client_factory/registry.py`, in `_LIB_CLIENT_REGISTRY`:
  `"echomem": ("echomem_client", "EchoMemClient"),`
- `scripts/utils/ingest_helpers.py`, add `"echomem"` to `_CHAT_TIME_LIBS`, so
  each turn arrives with its `chat_time`.

Search needs an entry too, in two places. Without them the run stops at the
first query with `No search function for lib 'echomem'` (found on the
2026-12-16 LoCoMo pass; this README said otherwise until #314):

- `scripts/locomo/locomo_search.py`, in its dispatch table:
  `"echomem": generic_text_search,`
- `scripts/utils/search_helpers.py`, in its dispatch table:
  `"echomem": generic_text_search,`

`search()` returns the newline-joined string `generic_text_search` expects.

## Running it

```sh
export ECHO_MEMORY_DATABASE_URL=postgresql://...   # a scratch database, never the live store
export ECHO_MEMORY_USER_ID=bench ECHO_MEMORY_AGENT_ID=omnimemeval
echo-memory init-db
```

The harness's published protocol is `gpt-4.1-mini-2025-04-14` answering and
`gpt-4o-mini-2024-07-18` grading. Match it exactly or the number is not
comparable to the table.

## Two configurations, and they are two systems

`ECHOMEM_EXTRACT=1` switches the adapter from storing turns to extracting
entities and facts first, with a conversational extractor that lives in the
adapter. It reads a session in chunks of up to 24,000 characters, resolves
relative dates against the session date, and writes what it finds through
`write_episode`, the way an agent holding the conversation would. One model
call per chunk; the server itself still never calls a model.

```sh
export ECHOMEM_EXTRACT=1
export ECHOMEM_MAX_SPEND_USD=10          # required; the run stops at this cap
export ECHOMEM_SPEND_LEDGER=results/echomem_spend.json
# The key falls back to ANSWER_API_KEY and the endpoint to ANSWER_BASE_URL.
# ECHOMEM_EXTRACT_MODEL defaults to gpt-4.1-mini-2025-04-14, the harness's own.
```

The cap is enforced from a ledger file shared by every worker, and a model
with no known price is refused, so a run cannot spend past it. Extraction
mode refuses to start without a key or a cap rather than quietly falling back
to verbatim. Check `ingest_report()["facts_written"]` before grading: an
earlier pass with the transcript distiller (`distil.candidates`) stored 0
facts on LoCoMo, and the 0.1662 it produced measured an answerer with no
memory.

Verbatim mode splits a turn over 4,000 characters, the most one fact holds,
into numbered parts, each its own utterance node. Long assistant turns in
LongMemEval and BEAM were otherwise refused whole. A connection the server
closed is reopened once; `ingest_report()` counts both (`turns_split`,
`reconnects`). Run a long pass under `caffeinate -i`: a pilot lost most of a
LongMemEval session set when the machine slept.

The difference is the whole reason the mode exists. Measured on the same two
turns:

| | verbatim | extracted |
|---|---|---|
| relation types | 1 (`said`) | 4 (`adopted`, `loves`, `moved_to`, `dislikes`) |
| node degrees | every utterance 1 | `Rusty` 3, `Caroline` 2 |
| entities reused across `add()` calls | never | yes |
| model calls at write | 0 | one per 24,000-character chunk |

Ingested as turns, LoCoMo gives Echo Mem **5,882 degree-1 leaves under one
relation type**. Nothing in that shape touches the graph, so a number from it
is evidence about flat vector and BM25 retrieval and about nothing else, in
either direction. Extraction mode is the configuration Echo Mem actually
sells, and it is the only one in which a benchmark result describes the
product.

Entities are deliberately **not** asserted new in extraction mode. That is
what lets a later session land on an entity an earlier one created. It also
means resolution can refuse: `write_episode` DEFERS on ambiguity and returns
successfully having stored nothing, so `ingest_report()` counts deferrals and
a run should print them. A silent deferral once cost a customer 25,000 facts.

## Context assembly: widening and order

Two opt-in switches change what the answer model is handed, not what is
stored. Both default off, so the protocol row is unchanged.

- `ECHOMEM_WIDEN=N` adds the N live facts written either side of each hit, in
  the same scope. In a verbatim store write order is transcript order, so a
  matched question arrives with the answer that followed it.
- `ECHOMEM_ORDER=transcript` hands the context over in the order it was said
  instead of the order it scored.

`locomo_evidence.py` measures the first without any model: for each LoCoMo
question it checks whether the gold evidence turns reach the context. On the
full verbatim store, 1,532 questions with mappable evidence, 29 December 2026:

| policy | evidence recall | all evidence present | facts | characters |
|---|---|---|---|---|
| top-20 (today) | 0.6758 | 0.6155 | 19.9 | 3,709 |
| top-7 + widen 1 | 0.7244 | 0.6619 | 18.7 | 3,444 |
| top-4 + widen 2 | 0.7351 | 0.6821 | 17.4 | 3,178 |
| top-10 + widen 1 | 0.7601 | 0.6991 | 26.6 | 4,863 |
| top-40 | 0.7366 | 0.6704 | 39.8 | 7,029 |
| top-20, engine `expand_sessions` | 0.6297 | 0.5679 | 20.0 | 3,336 |

Paired bootstrap against top-20 (2,000 resamples): top-7 + widen 1 is
+0.0485 recall [+0.0313, +0.0662]; top-4 + widen 2 is +0.0592 [+0.0393,
+0.0789]; top-10 + widen 1 is +0.0843 [+0.0678, +0.1018]. On LoCoMo,
widening by one turn beats doubling top-k at under half the characters. The
engine's `expand_sessions`, which adds session members as competing candidates
rather than appending neighbours, loses recall here, which is why it stays off.

`lme_evidence.py` runs the same policies on LongMemEval-S. On the full
verbatim store (500 questions, 247,858 facts, 0 ingest errors), 470 questions
with evidence, 2 January 2027:

| policy | evidence recall | all evidence present | facts | characters |
|---|---|---|---|---|
| top-20 (today) | 0.8987 | 0.8340 | 19.9 | 24,267 |
| top-10 | 0.8153 | 0.7191 | 10.0 | 11,260 |
| top-7 + widen 1 | 0.7868 | 0.6723 | 15.5 | 17,796 |
| top-4 + widen 2 | 0.7073 | 0.5468 | 14.3 | 15,757 |
| top-10 + widen 1 | 0.8562 | 0.7766 | 21.4 | 24,254 |
| top-20 + widen 1 | 0.9279 | 0.8830 | 41.4 | 44,889 |
| top-40 | 0.9312 | 0.8830 | 39.2 | 50,509 |

Here the result reverses. Against top-20, top-7 + widen 1 is -0.1119
[-0.1346, -0.0878] and top-10 + widen 1 is -0.0425 [-0.0606, -0.0252] at the
same characters; only top-20 + widen 1 gains (+0.0291 [+0.0182, +0.0420]), and
top-40 gains as much for a similar budget. A fact in the top-20 context
averages 1,219 characters here against 186 on LoCoMo, so a neighbour costs
more context and is less often the answer. Widening helps short conversational turns; it is not
a default, and it stays off in the engine.

Evidence recall is not the score. Whether the answer model uses the extra
turns, and whether transcript order helps it on temporal questions, needs a
paid answer-and-judge pass; no score is claimed for either until one runs.

## Two things to state with any number this produces

**A verbatim number measures the retrieval configuration, not the extraction one.** Echo
Mem's server never calls a model: in production the calling agent supplies the
entities and facts as part of a turn it was taking anyway. A benchmark harness
has no agent, so verbatim mode stores each turn as one fact and
retrieves over those. That is a faithful run of the write path and it costs
zero model calls, but it is not the same system as Echo Mem holding
agent-extracted facts, and the two have different recall. Publishing a number
from one while marketing the other is the mismatch that has already forced a
public correction elsewhere in this field.

**The embedder is a known ceiling.** `LocalEmbedder` defaults to
`all-MiniLM-L6-v2`, whose effective rank on the author's store is 43 of 384.
Any score here is bounded by that, and the bound is ours, not the harness's.

## Measured locally, 12 December 2026

Against a fresh scratch database on PostgreSQL 17:

| | |
|---|---|
| Write throughput, steady state | 34 ms/turn, 29 turns/s |
| First call | ~1.8 s, the one-time `LocalEmbedder` model load |
| Model calls at write | 0 |
| User isolation | verified both directions, no leakage |
| `delete_all` | verified, scope returns empty |

Throughput decays as the store grows (29 ms to 129 ms across 1,057 to 24,054
nodes, `docs/BENCHMARKS.md`), so size a full run from the upper figure.

`drop_scope` has no guard on the scope name: it deletes whatever it is handed.
The `omnimemeval:` prefix the adapter puts on every scope is the only thing
separating `delete_all` from a real store, so keep it.
