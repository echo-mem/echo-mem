# Echo Memory

[![CI](https://github.com/echo-mem/echo-mem/actions/workflows/ci.yml/badge.svg)](https://github.com/echo-mem/echo-mem/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/echo-mem)](https://pypi.org/project/echo-mem/)
[![Python](https://img.shields.io/pypi/pyversions/echo-mem)](https://pypi.org/project/echo-mem/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)

**Shared memory for AI agents, as a graph in your own database.** What Claude Code learns,
Cursor and Codex can recall. Every fact records who wrote it and when, and the server
never calls a model to store one. The graph layer and the vector layer underneath it are
both ours: no vector database to rent, no embedding API, and nothing of yours sitting in
an index somebody else runs.

Your Postgres is the system of record. Reads go through two storage layers built here,
**Echo Index** for vectors and **Echo Graph** for traversal, both exact and both
rebuildable from the database at any time. [What they are](#the-storage-layer-is-ours-too).

![Claude Code writes a decision with no model call; Cursor recalls it three days later and the fact still names who wrote it](.github/branding/demo.gif)

<sub>Every line above is real output, captured from these commands against a throwaway
database. The transcript is at
[`.github/branding/demo-transcript.txt`](.github/branding/demo-transcript.txt).</sub>

> Your agents start every session from zero. The usual fix is a notes file you paste into
> context, which grows until it is mostly irrelevant to whatever you are asking. Echo
> Memory is the other shape: facts connected to each other, and a query that returns the
> few that matter. On the author's own 325 fact store that is **96.7% less context** for
> the same answer, with the answer still present 87.2% of the time across 1,190 queries
> the harness derived from their own answers.

```
write_episode                          query_memory
  billing ──uses──▸ Razorpay             "how do we take payments"
    │ written by claude-code               ▸ billing uses Razorpay, not Stripe
    │ supersedes ──▸ Stripe                  written by claude-code, 3 days ago
    └ no model invoked                     ▸ 1,372 tokens, not 41,838
```

## Install

**Requires:** Python 3.11+ and Docker (for the database).

```bash
pipx install echo-mem
echo-memory quickstart
```

`quickstart` starts the database, applies the schema, and prints the `claude mcp add`
line that registers it, filled in with the port it actually used. The Postgres image is
published, so nothing compiles.

Or point it at a Postgres you already have. A fresh install needs `pgvector`
and nothing else - no extension a managed provider might not offer, and no
custom image:

```bash
pipx install echo-mem
export ECHO_MEMORY_DATABASE_URL=postgresql://user:pass@your-host:5432/yourdb
echo-memory init-db
```

`init-db` installs the whole schema in one step on an empty database. A
database that already holds an older Echo Memory schema is upgraded through
the migration chain instead, and that chain still needs Apache AGE, because
those stores were built when the extension was required and the chain has to
retrace how they got here.

Or use the hosted service and run no database at all:

```bash
pipx install echo-mem
echo-memory connect <key>          # a key from https://app.echo-mem.com
```

Then once per machine, so an agent knows *when* to record and recall rather than only
that the tools exist:

```bash
echo-memory install --global
```

> **Restart your client afterwards.** An MCP server is a long lived process that holds
> the code and config it started with, and an editable install does not change that.

> **The PyPI name is `echo-mem`, not `echo-memory`.** That name belongs to an unrelated
> hosted product. The import package and the CLI are both `echo_memory` / `echo-memory`;
> only the distribution name differs.

## Upgrading

```bash
pipx upgrade echo-mem
echo-memory init-db                # apply any new migrations
echo-memory reindex                # rebuild what the new code derives
```

Both steps, in that order, and neither is optional on a store that predates the version
you just installed.

**Skipping `init-db` fails loudly.** A read against a schema older than the code raises an
undefined column, which is the good case: it stops rather than answering from something it
half understands.

`echo-memory index build` too, if you have Echo Index switched on: segments are derived
from Postgres the same way the embeddings are, and a schema change that moves what they
are derived from leaves them describing the old shape. `index status` reports drift per
scope, so it also tells you whether you needed to.

**Skipping `reindex` fails silently, which is worse.** Derived data that the new code reads
differently is still the old data, and nothing errors. Concretely, on an upgrade to 0.5.3
the lexical corpus statistics are treated as stale until rebuilt, so BM25 stays off and
your queries keep ranking by `ts_rank` while the setting reports as on. `reindex` rebuilds
the embeddings and those statistics together. `echo-memory health` tells you afterwards.

## Usage

```bash
echo-memory status                 # what each scope holds, and which agents have written
echo-memory health                 # a score, what is weak, and what to do about it
echo-memory dashboard --serve      # the graph, in a browser, localhost only

echo-memory why <fact_id>          # the full audit trail for one fact
echo-memory recall "<question>"    # query the store from a terminal
echo-memory export                 # everything, as JSON

echo-memory install --for cursor   # wire one client, project scoped
echo-memory adopt                  # wire every MCP client on the machine, each with its own id

echo-memory infer-causal-hints     # type the facts whose own sentence states a cause (dry run)

echo-memory eval                   # retrieval quality against your own store
echo-memory eval --context         # what a recall costs against injecting everything
echo-memory eval --context --sweep # the same, as a curve across corpus size
echo-memory eval-external locomo <path>       # LoCoMo, the corpus the published figures use
echo-memory eval-external longmemeval <path>  # LongMemEval, the same
echo-memory calibrate              # is entity resolution trustworthy on your data
echo-memory benchmark              # write, query and digest latency
echo-memory judge                  # retrieval scored on questions written before the answers
echo-memory judge-external         # QA accuracy for a finished eval-external run
```

Operating a store, rather than using one:

```bash
echo-memory index status           # Echo Index: which scopes are built, and how far each has drifted
echo-memory index build [scope...] # build or rebuild segments; --stale acts only on drift
echo-memory index prune [scope...] # drop superseded segments, never the live one

echo-memory embedding              # which model the vectors came from, and changing it

echo-memory graph                  # a scope's graph, as text or JSON
echo-memory merge                  # fold one node into another, once confirmed to be one entity
echo-memory unmerge                # take back an alias a node absorbed from a different entity
echo-memory relation               # list or revoke declarations that a relation holds one value at a time
echo-memory reattribute            # set the project on facts written before projects were recorded
echo-memory distil                 # read facts out of a session the harness already recorded
echo-memory bootstrap              # import the work that already exists on this machine
echo-memory analyse                # first run comprehension pass for an existing project
echo-memory reconcile              # re-notice memory files the capture hook missed
echo-memory pending                # memory files noticed but not yet in the graph
echo-memory install-hooks          # register every capture hook in ~/.claude/settings.json
echo-memory skill                  # print the usage instructions, for a client with no config file
echo-memory trial                  # record and review v1a exit criteria observations
```

`embedding` is the one command here that changes a column's type. pgvector will
not cast a 384-vector to a 768-vector, so a different model means recomputing
every vector; the command loads the model first, embeds everything, and then
does the widening, the write-back and the index rebuild in a single
transaction. A store holding vectors from two models does not error, it ranks
worse than either model alone, and nothing short of an eval would show it.

Answering for the data, which is the part a compliance review asks about:

```bash
echo-memory forget                 # erase facts outright, for a data subject's deletion request
echo-memory retain                 # how long this scope keeps a fact, and enforcing it
echo-memory verify                 # has any fact been changed behind this store's back
echo-memory exchange               # signed, redacted knowledge bundles between organisations
echo-memory trust                  # record and read whether a fact was ever checked, and by whom
```

Those five are deliberately not MCP tools, and a test reads the published
tool list so that adding one later fails. Irreversible deletion of a scope,
one prompt injection away from any agent holding a key, is not a trade worth
making, and neither is handing one organisation's memory to another.

`trust` is the strongest of the five in one specific sense: it is the only
thing in this store that decides WHICH facts a read returns rather than the
order they come back in, so a tool for it would let any agent holding a key
mark its own claims `verified` and its inconvenient ones `rejected`.

Note that `trust` and `verify` are different jobs with confusingly close
names. `verify` asks whether the store has been tampered with, by checking the
attestation chain. `trust` records that a person checked a claim, which is what
`trust/states.py`'s six states are and what the lesson layer filters on.
`trust lessons` is also the only thing that explains an empty lesson list: it
prints which of the three bars was not cleared, because "no lessons" covers
both a scope whose outcomes disagree and a scope where nobody has verified
anything, and those have different owners.

`exchange` is one directional and there is no federation API. An export is a
signed file whose signature covers the redacted content, so what a recipient
verifies is what was actually sent. An import lands in a quarantine scope that
ordinary retrieval is not given, at `confidence: inferred`, and becomes
readable only when a named verifier promotes the bundle. Revoking one stops
the scope being readable from then on; it cannot recall facts already returned
into an agent's context, which is a property of having handed data over rather
than a gap, and `exchange export` says so before it writes anything.

### The nine MCP tools

| Tool | What it does |
|---|---|
| `write_episode` | Store entities and the facts connecting them. No model call. |
| `query_memory` | Hybrid vector and full text retrieval, fused by reciprocal rank. Full text ranks by BM25. Takes `as_of` to read the store as it stood at an instant, `about` to return the facts recorded against one or two named entities, and `include_superseded` to return the values a single-valued relation used to hold, each with the instant it was retired. |
| `trace_cause` | Causal chains through the entities a subject matches, not a ranked list. |
| `record_recall_save` | Mark that a recalled fact saved re explaining something. Refuses a fact no read returned. |
| `get_audit_log` | Every change to memory, with a plain language reason. |
| `declare_relation` | Declare that a relation holds one value per subject in a scope, so a new value retires the old one. Undeclared relations keep every value. Refused over data that already holds two. |
| `alias_relation` | Declare that two relation names are the same slot in a scope, so a value under either retires the value under the other. Refused if it would make a chain, or two live values of one slot. |
| `pending_documents` | Memory files this project wrote that the graph has not heard about. |
| `mark_ingested` | Close one of those out. |

## What you get

**A graph, not a list.** Entities are nodes and a fact is an edge between two of them.
Two sessions that never knew about each other resolve onto the same entity by name, so
the second inherits what the first learned.

**Bounded retrieval, designed but not built.** The plan is that old, rarely read memory
demotes into higher level summaries over time, with nothing discarded and every summary
still edged back to the facts it came from. None of it exists yet: there is no tiering,
no summarisation, and retrieval today walks every active fact in the scope. It is
described in [`docs/designs/`](docs/designs/) and listed below as v1c, and this paragraph
used to claim it in the present tense.

**A ranked answer that says why each fact is in it.** Every returned fact carries
`score`, its cosine similarity to the query, `rank`, its position, and `matched`, the
channels that found it. `score` is deliberately not the fusion number: reciprocal rank
values are sums of 1/(k+rank) and mean nothing from one query to the next, while a
similarity means the same thing every time, which is what a caller thresholding on it
needs. It is computed for every fact returned, including the ones only full text search
found, because which channel retrieved a fact is an implementation detail and has no
business reaching a field callers read as relevance.

**The full text channel ranks by BM25.** Postgres's `ts_rank` counts term occurrences and
nothing else: no inverse document frequency, so a word in every fact of a scope counts as
much as one in three; no saturation, so repetition scales linearly; no length
normalisation, so a long fact is punished for being long. On 324 real prompts the rank 3
and rank 4 scores were identical in 59% of them, and reciprocal rank fusion reads rank
position and never the score underneath it, so a channel ordered by scan order handed the
fusion a coin flip.

BM25 is computed in SQL rather than installed, so no extension is added to your database.
Corpus statistics are rebuilt amortised on write inside the transaction that already holds
the scope's lock, and by `echo-memory reindex`; a scope that has none falls back to
`ts_rank` rather than ranking on statistics it does not have. `ECHO_MEMORY_LEXICAL_BM25=0`
returns to `ts_rank` everywhere.

**Facts about an entity, which resemblance cannot express.** `query_memory` takes
`about`, one or two entity names, and returns only the facts recorded against them. One
name gives the edges incident to that node; two give the edges between them in either
direction, which is "both names in the same fact" without going near the fact text.

This is not a ranking improvement and it is not a substitute for one. A query about one
team returns a semantically close fact about a different team because the wrong fact
genuinely does resemble the question, and no amount of better ranking removes it.
Identity is not similarity, and a fact is an edge between two nodes, so asking which
entity a fact is about is structural and exact.

Name matching is exact and case insensitive, never a substring, because a short name is a
substring of longer unrelated words. A name nothing is recorded under returns no facts
rather than the nearest thing, and so does a pair with no fact joining them: that is real
absence and it means nobody recorded this, not here is something adjacent. More than two
names is refused rather than answered empty, because an edge has two endpoints and a fact
about three entities is a question this model cannot express.

**`about` on its own is "everything you hold about this entity."** No query string, newest
first, honouring `top_k` and `as_of` like any other read. That is the shape a multi-user
product most wants and the one that used to be missing: the hosted integration guide tells
a support chatbot to encode its end user as an entity name and recall against it, which is
how one memory keeps many users apart, and "give me this user's facts" could not be asked.
The closest thing was inventing a query string broad enough to match everything, which is
the fact-text workaround `about` exists to replace, with resemblance left deciding which
entity the answer was about. The response says `ordered_by: recency` and its facts carry
no `score`, because nothing was ranked and a number that means nothing is worse than no
number.

An empty answer now says which kind of empty it is. A name nobody has heard of and a name
with nothing recorded against it used to be the same empty list, and they are opposite
instructions: one is a typo to fix, the other is an absence to accept.

**The history the store has always kept is readable.** Every fact has carried `t_valid`
and `t_invalid` since the first migration, and the read path had only ever asked whether a
fact is current, so the store paid to keep the whole record of what a scope believed and
could not answer the first question a post mortem asks. `query_memory` takes `as_of` in
unix seconds and every channel honours it: vector, full text, the graph hop, the digest.

Supersession is what makes that more than a curiosity. Writing the same source, target and
relation again with a **changed** claim does not edit the old fact, it ends it: the old
edge takes a `t_invalid` and stays queryable. Nothing is ever rewritten, so the history is
real rather than reconstructed, which is the property the memory reconsolidation
literature gives up and the reason this project refuses that idea.

Restating an **unchanged** claim is not a change and no longer counts as one. If the fact
text, the confidence and the causal hint all match the edge already there, the write is
skipped and reported under `restated`. It used to create a second edge, end the first, and
emit a supersession whose `before_fact` equalled its `after_fact`. That is the mechanism
behind one customer edge carrying 47 versions of a single sentence, and behind 543 writes
producing 112 facts while every one of them was billed. It also makes a retry safe: with
no idempotency key, a caller retrying a write that had actually landed used to burn a
version on it.

**Every write answers whether it stored anything.** `write_episode` can end with an empty
`edges_created` four different ways, and from the caller's side they used to be
indistinguishable without knowing which other key to inspect. Each one now reports
`stored: false` and names itself in `not_stored`: `refused` (validation rejected it),
`deferred` (an entity mention was close enough to an existing node to be worth asking
about and not close enough to merge), `unchanged` (every fact already existed word for
word) and `no_facts` (the episode asserted none). A refusal carries the same keys as a
success, so one check works on every path, and `retryable` separates a database blip worth
retrying from a validation error that will fail forever. A write that stored some of its
facts and held the rest says `partial`.

The deferral is the one that cost real data, because it looks most like success: a well
formed response, no error, `isError` false, and nothing written. A customer loading 26,633
facts read that as 26,633 successes and stored 1,650.

**Provenance on every fact.** Who wrote it, which tool, which project, when, and which
reads returned it. A superseded fact is never deleted. It stops being drawn and stays
reachable with its history.

**Causal typing, and a walk over it.** A fact can carry `causal_hint`: one of
`caused_by`, `led_to`, `enabled_by`, `blocked_by` or `contradicts`, set by the agent's
own read of what the session said and never inferred statistically. `trace_cause` walks
those links and returns chains rather than a ranked list, because the answer to "why did
this happen" is an ordered chain and similarity cannot produce one. "A led_to B" and "B
caused_by A" are one claim written from opposite ends, and both assemble into the same
chain.

A fact with no hint is associative, which is the default and usually correct. An empty
answer from `trace_cause` says which kind of empty it is: nobody recorded a cause here is
a different fact about a store than there are no chains.

**Filling it in, for a store that predates it.** Facts written before 0.5.0 carry no
hint, so on an existing store `trace_cause` has nothing to walk.
`echo-memory infer-causal-hints` re-reads the fact text already stored with your own
model (`ECHO_MEMORY_LLM_API_KEY`, `ECHO_MEMORY_LLM_MODEL`) and types the edges whose own
sentence states the relation. Dry run by default; `--write` applies what it printed and
`--clear --write` takes it back.

This is extraction done late, not causal discovery, and the difference is enforced rather
than promised. A sentence with no causal connective is never sent to a model, so
co-occurrence is refused before it costs anything. Every proposal has to quote the words
that state the relation, and a quote that is not literally in the fact is dropped, so a
model reasoning from the world instead of reading the sentence gets nothing stored. Each
hint written is audited and marked as extracted late, which is what makes `--clear`
able to remove exactly these and never one you wrote at write time.

**No inference on the write path.** Extraction happens in the calling agent, so storing
a memory invokes no model on the server. Three commands in the engine reach a provider and
all three are worth naming rather than glossing: `infer-causal-hints` above, `distil`, and
`judge-external`, which grades a finished benchmark run. None is an exception to the claim.
Each is a command a person types against facts already stored, none runs as part of a
write, a migration or a hook, and `src/echo_memory/cli/llm.py` holds the only outbound
request in the engine, so a store that runs none of them never causes a model call. The cost moved rather than vanished: the agent
has to arrive with entities and facts already extracted, which is what the
[tool contract](docs/DEVELOPMENT.md) spells out. The comparison that makes this matter is
Zep/Graphiti, the closest architectural match, whose own description of ingestion is that
"every episode triggers multiple LLM calls" and that "write cost scales with volume".

The obvious reply is that cheap writes are cheap because they do less, and that reply is
correct on the mechanism. [`docs/WRITE-COST.md`](docs/WRITE-COST.md) answers it properly,
including the two measured costs of the choice: the Stop gate fired seven times and
produced one fact, and a write touching an ambiguous entity is deferred rather than
stored. The deferral is still the cost; what has changed is that the call now says so
instead of returning as though it had succeeded.

**Any MCP client.** A coding assistant, a chatbot, an ops agent, or something built in
house. Coding agents are where this is proven, not what it is limited to.

## Six capabilities on top of the graph

Machines reporting outcomes, a read across several memories, whether a claim was ever
checked, routing and a token budget for that read, signed bundles between organisations,
and the identity the hosted service binds a credential to.

**Five of the six are in the engine; agent identity is not.** That sentence used to read
"all of it is in the engine, so self hosting gets all of it", seven lines above the row
that says agent identity is cloud only. Both cannot be true, and the row is the one that
matches the code: `src/echo_memory/` has no agent module and no agent table. Self hosting
gets five.

| | |
|---|---|
| **Collective learning** | A validated door for what CI runs, deploys and test suites report, a single writer behind it, and lessons derived at read time. A lesson is never stored: retire one supporting outcome and it stops being produced |
| **Knowledge networks** | `query_across` asks several scopes and fuses one ranked answer. With one scope the answer is byte identical to `query_memory` |
| **Agent identity** | A registry of the agents an account has, and runs recording what changed underneath one. Cloud only, because the engine has no concept of a principal |
| **Trust and verification** | Six states, append only, with their own tamper evident chain. Only `rejected` removes a fact from an answer, and only a verifier can set it. `echo-memory trust` is where a verifier sets one |
| **Context intelligence** | Which scopes are worth asking, decided with no model call, and an answer cut to a token budget that says what it dropped |
| **Knowledge exchange** | `echo-memory exchange`: a signed, redacted file. An import lands in a scope ordinary retrieval is never given until a verifier promotes it |

Two of these are off until an operator turns them on: `ECHO_MEMORY_TRUST_RETRIEVAL`
and `ECHO_MEMORY_LESSONS` both default off.

**What "in the engine" means, exactly.** Each of these is a Python API plus its tables.
Two have a command: `echo-memory exchange` and `echo-memory trust`. This line used to say
exchange was the only one, while the table two rows above named `echo-memory trust` in its
own description. This release registers
exactly 9 MCP tools: the seven 0.5.7 had, unchanged in name and in every parameter they
had then, plus `declare_relation` and `alias_relation`. None of the six capabilities above is among them, so
nothing above reaches an
agent until something calls it: your own code, a future command, or the hosted service.
The event door in particular is an acceptance policy and an inbox, not a socket; a CI job
cannot post to the engine. `docs/INTELLIGENCE.md` names the entry point, or the absence of
one, per capability.

[`docs/INTELLIGENCE.md`](docs/INTELLIGENCE.md) is the guide: the API for each, what it
costs, every environment variable, and a section per capability on what it does not do.

## Numbers, and how they were taken

Every figure comes from this repository or a live store, with the command that reproduces
it on yours and the size of the store it was taken against. The corpus is small and the
noise floor is stated, because a difference nobody sized is not a result.

Two of these describe the store rather than the product. `eval --context` and
`eval --ablate` build their queries from the facts they are scoring, so the labels are
free and the absolute values belong to this store alone; they are honest about a
difference between configurations and say nothing about how echo-mem would rank on
somebody else's data. The two external rows are the ones to compare against anything.

| Measure | Value | Reproduce |
|---|---|---|
| Context per recall vs injecting everything | **96.7% less** on a 325 fact store, hit@10 0.872 over 1,190 queries derived from their own answers, so read it as a token ratio with a floor attached rather than as accuracy | `echo-memory eval --context` |
| The same saving across 8x of corpus growth | 75.5% at 32 facts rising to **96.4% at 261**, hit@10 0.900 to 0.946 | `echo-memory eval --context --sweep` |
| LoCoMo retrieval, 1,982 questions, 5,882 turns | recall@10 **0.643**, hit@10 0.700, MRR 0.485, session@10 0.907 | `echo-memory eval-external locomo` |
| LongMemEval retrieval, 90 questions, 15 per type | session@10 **0.937**, recall@10 0.727, MRR 0.428 | `echo-memory eval-external longmemeval --per-type 15` |
| Lexical BM25 against `ts_rank` | **+0.0271** MRR on entity_pair [+0.0083, +0.0481] and on multihop [+0.0166, +0.0381], the other two shapes inside noise, none worse | `echo-memory eval --ablate`, the `without BM25` row with its sign reversed |
| Server side model calls per write | **0** | `echo-memory benchmark` |
| Write, query, digest latency (median) | 24ms, 17ms, 4ms, against a 250 fact scope | `echo-memory benchmark` |
| Entity resolution AUC | **0.760**, 95% CI [0.624, 0.880], over 26 confirmed same and 155 confirmed distinct | `echo-memory calibrate` |

That last row is the one to read carefully, and it is here on purpose. The interval
clears chance, which an earlier and much wider one did not - this row read 0.666 with a
95% CI of [0.421, 0.881] until enough pairs had been judged to narrow it. The unattended
merge is still switched off, and the reason is no longer the interval: at the automatic
bar of 0.92 precision is 80% over five reviewed pairs, and the audit log showed that path
had fired once in the system's entire history. Four in five is not a bar to merge
somebody's entities on unasked, so a near match is offered for confirmation instead.

Every figure in that row is reproducible by running the command beside it, which is the
only reason it is quotable. It is recomputed from the judgements in your own store, so it
moves as you judge more pairs - the numbers above are this store on 2026-12-03.

The LoCoMo row is retrieval, not QA accuracy. Published LoCoMo results have a model write
an answer and a second model judge it; this asks only whether the turn holding the answer
came back, which is a ceiling on QA accuracy rather than a substitute for it, and is not
comparable to anybody's published QA figure. It also feeds raw dialogue turns, which skips
the extraction step this design pushes to the calling agent, so it is a floor as well as a
ceiling. The worst row, multi hop at recall@1 0.099, is in
[`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) with the rest.

The context saving is measured against a specific baseline, stated so it cannot be read
as more than it is. Not "no memory at all", which is however long a human spends re
explaining and is unmeasurable. It is the thing people do instead: keep the project's
notes in one file and paste the whole file. On that store the file is 325 facts, about
41,838 tokens; a recall returned 1,372 on average. The hit rate belongs beside it, because
a recall that returned nothing would score 100%.

## The graph

Memory is a graph, not a list of notes. Entities are nodes; a fact is an **edge** between
two of them. That is the whole data model, and everything else follows from it.

![The memory graph](docs/images/graph-overview.png)

Three projects here. `checkout-api`, `mobile-app` and `data-pipeline` were recorded in
separate sessions and never told about each other, yet the picture already separates them,
because separation is a property of the edges rather than a label anyone applied.

**Clusters come from structure.** Densely connected facts are grouped by label propagation
over the edges, and each cluster is named after its most connected node. That is why
`data-pipeline` sits apart: nothing it knows touches payments. It is also why
`checkout-api` and `mobile-app` share a cluster despite being different codebases. They
genuinely share an idea, and the graph found it rather than being told.

**Components are the stronger claim.** Two nodes in different components have no path
between them at all, which is the strongest statement this graph can make that two
memories are unrelated.

### Click a node: everything it takes part in

![A node selected](docs/images/graph-node-selected.png)

`idempotency keys` is the largest node here and nobody made it large: seventeen facts from
several services resolved onto one entity by name. The panel lists every one, with which
agent wrote it and when.

### Click a link: why memory believes it

![A fact selected](docs/images/graph-fact-selected.png)

Not a tooltip. Who wrote the fact, in which project, when, and how each of its entities
resolved. `echo-memory why <fact_id>` prints the same trail in a terminal.

### Seeing your own

```bash
echo-memory dashboard --serve --open
```

The images above come from a synthetic dataset (`scripts/demo-seed.py`) rather than a real
store, for the obvious reason: a real memory graph is full of hostnames, account numbers
and client names.

## Wiring more than one tool

**Give each client its own `ECHO_MEMORY_AGENT_ID`.** Cursor should say `cursor`, Claude
Desktop `claude-desktop`. Memory is shared either way, but a fact records which tool
learned it, and two tools claiming the same id makes cross tool recall impossible to see
afterwards.

```bash
echo-memory adopt                  # every MCP client on the machine, each with its own id
echo-memory install [path]         # one project: MCP config plus a skill, committed with the code
```

`adopt` shows the diff before writing anything.

[`docs/MCP.md`](docs/MCP.md) is the tool reference: all nine schemas read from the live
registry, which five the hosted endpoint serves and why two of the others cannot be, and the
Claude Desktop config shape, which differs from every other client's and used to be
written wrongly without saying so. For an agent that does not speak MCP at all, see
[`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md).

## Is the graph in good shape?

```bash
echo-memory health
```

A score, what is strong, what needs attention, and what to do about each, including what
recall has cost: how often memory was read, how often a read returned anything, roughly
how many tokens were injected, and how many saves those reads produced. Writes were
counted from the start; reads were not counted at all, so nothing could answer whether
recall earns what it costs. It exists to be run when you have no question, because a store
can look healthy by every other number while most of its facts came from a bulk import,
the last real write was a week ago, and only one of several wired agents has ever written
anything. `--json` for machine readable output.

Nothing in it is gated. The paid plan sells hosting; diagnostics about your own data are
not a thing to withhold from the person whose data it is.

## Architecture

**The graph layer and the vector layer are both ours, built in house.** Nothing in the
read or write path is rented: no managed vector database, no graph service, no embedding
API. Your facts are never held in an index somebody else runs, and no part of a query is
billed by a third party.

**Graph layer** Entities are nodes and a fact is a typed directed edge between two of
them, carrying who wrote it, which tool, which project, and when. Supersession retires a
claim without deleting it, so the old version stays reachable with its history. Entity
resolution lands two sessions that never met on the same node. All of it is ours, and all
of it is in this repository.

**Vector layer** Embedding, indexing and similarity, computed on the machine holding the
store rather than called out to. A self hosted install sends none of your text anywhere,
to write or to read, which is a privacy property rather than a performance one: there is
no step at which a fact is handed to a vendor. The embedding model is fetched once, the
way any dependency is, and then runs locally.

**Retrieval** Hybrid vector and full text search fused by reciprocal rank in v1a, with
the full text side ranked by BM25 computed in SQL over per scope corpus statistics. Every
stage of that belongs to this project, so an improvement ships as a version bump rather
than a feature request to somebody else. Multi hop associative retrieval is v1b, and it
is gated on a measurement rather than a date: 259 questions that no single fact answers
score MRR 0.242 today, and anything shipped here has to beat that. Personalised PageRank
now exists as a retrieval channel behind `ECHO_MEMORY_PPR`, off by default and not
promised: it ranks the facts near the entities a query named, for the `entity_single`
shape the path channel does not serve, and it stays off until `echo-memory eval --ablate`
measures it against the one hop expansion's -0.099 on that shape. The one hop graph
expansion that was measured ships off, because it scored worse.

### The storage layer is ours too

Postgres is the **system of record** and takes every write. It is not, by itself, what
answers a read. Three packages in this repository sit between a query and the database,
and each one is installable on its own:

```
echo-segment   the file format: immutable, memory-mapped, one file per scope
               per generation. Knows nothing about facts, agents or SQL.
    |
    +-- echo-index   vectors in a segment    -> similarity
    +-- echo-graph   a CSR in a segment      -> traversal
```

Everything there is **derived**. A segment is rebuilt from the tables, never written
through, and is never the only copy of anything, so a bug in this layer costs a rebuild
rather than data. With a scope's segment absent, or `ECHO_MEMORY_INDEX=0`, reads fall
back to the SQL path silently and completely.

**[Echo Index](docs/ECHO_INDEX.md) is exact, not approximate.** The index it replaced was
a single global HNSW with no `group_id` in it, answering per scope questions, which is
the filtered-ANN problem in its purest form. Measured on the author's live store, 1,082
vectors of 384 dimensions, warm cache:

| path | latency | recall@10 |
|---|---|---|
| pgvector HNSW, `strict_order` | 0.312 ms | 0.633 |
| pgvector HNSW, `relaxed_order` | 0.290 ms | 1.000 |
| Postgres exact scan, index refused | 0.307 ms | 1.000 |
| the same vectors, contiguous `float32` | **0.007 ms** | 1.000 |

The three Postgres figures agree because all three pay heap tuple deserialisation,
varlena decoding and executor overhead per row. The arithmetic was never the cost. At
seven microseconds an approximate index has nothing left to win and recall to lose, so
there is no ANN structure here and no parameter that can be set wrong. Recall is 1.000
by construction. Whole read path, identical results over 150 queries: 1,082 facts
3.04 ms to 1.18 ms, 512 facts 2.06 ms to 0.62 ms, 499 facts 2.00 ms to 0.57 ms.

**[Echo Graph](src/echo_graph/README.md) answers a hop by slicing an array.** A
compressed sparse row over one scope, so traversal needs no plan, no join and no round
trip per hop. The measurement behind it, on our own store: the same question through
Cypher planned as a sequential scan at 3.75 ms, and as an index-only scan against a
plain table at 0.026 ms. **It takes no writes at all**, which is the likeliest
misreading of a layer that replaced Apache AGE in 0.7.0: your database still does the
writing, the transactions and the durability, and this only answers traversal faster.

Both are the wrong tool for one large unpartitioned corpus, and say so. The design point
is many small scopes, each queried on its own. The live store's are 1,082, 512 and 499
facts.

**Interface** [Model Context Protocol](https://modelcontextprotocol.io), so any compliant
agent reads and writes the same graph.

**What it all sits on** One PostgreSQL instance, with `pgvector`, from a single local
agent up to an organisation wide shared graph, with no forced migration later. The
*substrate* is deliberately ordinary: there is nothing new for anyone to operate, back up
or learn, and no second engine to introduce into a stack that already has one. The graph
is two ordinary tables rather than a graph extension, which is what lets a managed
Postgres host it.

Ordinary substrate is not the same as a plain Postgres deployment. Echo Index and Echo
Graph above it are where the read path's work is, and they are ours. The point of keeping
the bottom boring is that the layers that are not boring stay **derived**: you can delete
every segment on disk, lose nothing, and get them back from the database.

## Status

Early and staged, on purpose. See [`docs/designs/`](docs/designs/) for the architecture
and the v1a to v1b plan.

| | |
|---|---|
| **v1a, built** | Basic recall. Nine MCP tools, 43 CLI commands, on PyPI and in the MCP registry. |
| **v1b, part built** | Causal typing and `trace_cause` shipped in 0.5.0. Multi hop associative retrieval has not: 259 questions no single fact answers score MRR 0.242 today, and that number is what the rest of v1b has to beat. |
| **v1c, designed** | Consolidation: hot, consolidated and archived tiers, so retrieval cost stops tracking total facts written. Nothing implemented. |
| **v1.1, planned** | Organisation wide tenancy: per agent, per team, or org wide graphs. |

The validated wedge driving v1a is memory shared across coding agents, which is the
author's own daily pain and the case with the most evidence behind it. Everything else is
the target this architecture is built toward.

## Hosted

[app.echo-mem.com](https://app.echo-mem.com) runs the database for you: **$149 a month**
for 1,500,000 units, where a unit is one fact written or one fact returned. It is paid
from the first key, because hosting is the thing it charges for, and it runs the same
published package you would install yourself.

Running it yourself is free, for anything, at any size, with no account and no feature
held back. Apache 2.0 attaches no employee count, no revenue threshold and no agreement
to that. If you want the database run for you, or a commercial arrangement around it,
[talk to us](mailto:hello@echo-mem.com) by choice rather than by obligation.

<details>
<summary>Contributing</summary>

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Issues and pull requests welcome; please read the
design docs first so proposals fit the staged build plan. Commits need a sign-off line,
`git commit -s`, which is the [Developer Certificate of Origin](DCO.md). There is no
contributor agreement to read.

The most useful contribution is a measurement that disagrees with one of the numbers
above. Run `echo-memory eval`, `calibrate` or `benchmark` on your own store and open an
issue with the output.

</details>

## License

**Apache 2.0.** See [`LICENSE`](LICENSE). Run it, fork it, build on it, ship it in your
product, at any size, with no agreement and nobody to ask.

For about a month this was not true. Versions 0.5.0 to 0.5.5 shipped under the Business
Source License, which made production use free only below fifty people and $5M of revenue.
That is withdrawn. Ateleir Tech holds the copyright in the whole work and relicenses all of
it, those versions included, so the grant only ever got wider and nobody lost a right they
already had.

The reasoning, since a project that changes its licence twice owes you one: the restriction
was protecting the wrong thing. What makes this hard to run is not the source, it is a
Postgres with `pgvector` that somebody has to operate, back up and upgrade.
[The hosted plan](https://echo-mem.com) sells exactly that and is unaffected by the
licence. That burden is smaller than it was - dropping Apache AGE removed the custom
Postgres image, so a managed database can run this now - and the argument is weaker for
it, which is worth saying plainly rather than leaving a sentence standing that was
written when the answer was harder. Meanwhile the restriction was costing the thing the project most needs, which is
for people to be able to use it without reading a grant first.

What is not Apache 2.0 is the hosted service itself: the metering, billing and tenancy that
only exist because somebody is being invoiced. None of it sits in the read or write path.

<!-- The MCP registry proves you own a PyPI package by finding this line in the
     package's own description. It has to survive into the built distribution,
     which is why it lives in the README rather than in a workflow.

     It is checked against the README of the version ALREADY ON PyPI, which
     makes the ordering strict: this name cannot be published to the registry
     until a release carrying this line has reached PyPI first. The release
     workflow does PyPI before the registry for exactly that reason, so the
     first automated publish is the first release after this change. -->
mcp-name: com.echo-mem/echo-mem
