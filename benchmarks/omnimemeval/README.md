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
