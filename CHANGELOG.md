# Changelog

Notable changes per released version. Anything that changes what a user gets,
what a number means, or what the database looks like belongs here; refactors
and test work do not.

Versions before 0.4.0 predate this file. Their history is in the git log and in
the pull requests, which carry the reasoning rather than just the diff.

## Unreleased

- **Exchange bundles can be signed post-quantum** (`ed25519+ml-dsa-65`; #320). ed25519 falls to a large quantum computer, which recovers the private key from the public anchor every partner holds. The hybrid signs the manifest with ed25519 and ML-DSA-65 (FIPS 204) and verifies only if both halves hold, so a forgery needs both broken. Declare it as `key_id:ed25519+ml-dsa-65:<128 hex chars>` in `ECHO_MEMORY_EXCHANGE_KEYS`; two-part entries keep their old algorithm, so nothing changes until you rotate. A stripped ML-DSA half is refused by the existing algorithm-from-the-anchor rule, and both halves sign under a domain prefix. Needs `cryptography` 47+ on OpenSSL 3.5+; without it, signing refuses rather than falling back. Anchors are 1,984 bytes and signatures 3,373. HMAC-SHA256 is unchanged: a symmetric 256 bit MAC is not what a quantum computer breaks.
- **`write_episode`'s input schema now says what an entity and a fact are** (#313). Both arguments were published as arrays of untyped objects, so the required fields and the closed sets for `confidence` and `causal_hint` were only in the description, which a client may truncate. The schema now lists them, with `maxItems`, `valid_from` and short field descriptions, built from the validator's own constants. It describes and does not validate: a bad call still reaches the validator and is refused as `stored: false`, not as a transport error. `echo_memory.ingestion.schema` exports the two types for the hosted service.
- **One `write_episode` call could retire a fact it had just written, and still report `stored: true`** (#311). A fact's identity is `(source, target, relation_type)`; two facts in one call with one identity and different text (two passages that both `describes` one page) were treated as a correction, so the second retired the first inside the same transaction and the loss showed only as a `superseded` entry. Such a call is now refused before anything is written (`not_stored: "refused"`, not retryable), and the error names both facts by position and the three ways to keep both. Identical duplicates are still a restatement. Two different names the caller resolved onto one node are caught too, and roll the episode back whole. Across calls nothing changes: a later fact with an existing identity still supersedes.
- **`write_episode` accepts 200 entities per call, up from 50** (#312), matching the 200-fact limit. A load that gives each fact its own target entity (passages of a page, rows of a table) used to run out at 49 facts. Measured on a fresh store with the local embedder, one fact per passage, median of 5: 50 entities 0.58 s (11.9 ms/fact), 100 entities 0.75 s (7.6 ms/fact), 200 entities 1.23 s (6.2 ms/fact). One 200-entity call is faster than the four 50-entity calls it replaces.

## 0.8.0

- **A writer can declare two relation names the same slot** (`alias_relation`, the ninth MCP tool; #301). `alias_relation(scope, alias, canonical)` says `alias` is another name for `canonical`, and a single-valued key reads through it: once `canonical` is declared single, a value written under either name retires the live value under the other. Facts keep the name they were written with. Aliases are one step deep (a chain is refused, naming the name to use), cardinality lives on the canonical (`declare_relation` refuses an alias name, and an alias with its own declaration is refused), and an alias over a single-valued canonical is refused while a subject would hold two live values of the joined slot. Entity merge and `include_superseded` read through aliases too. Undoing one is an operator command, `echo-memory relation unalias`, which un-retires nothing; `relation aliases` lists them. Both acts are audited (`relation_aliased`, `relation_unaliased`), and a whole-scope erasure removes a scope's aliases. Migration 0051 adds the `relation_alias` table. `relation_hints` now names `alias_relation`, and is silent for a name already declared the same slot as one the subject carries.
**A write now says which relation names its subject already carries.**
Supersession keys on the relation name, and agents reused a name for the same
slot 0.190 of the time (#298), so a corrected value under a new name retired
nothing. When a write puts a relation name on a subject that has never carried
it, and the subject holds other live facts, the response carries
`relation_hints`: the subject's live names, most recent first, at most five per
subject and five subjects per call. Absent otherwise, so a writer that keeps to
existing names sees no change. Computed after the commit with no model call;
a failure producing it costs the hint and never the write. This is the first
half of #301. Whether it moves the 0.190 is not yet measured: that needs writes
made after it ships.

**A changed value did not supersede: both employers stayed live.** Writing
`Alice employed_by Acme` and then `Alice employed_by Globex` left both facts
current, and every read returned both. A fact's identity is `(scope, source,
target, relation_type)`, so a new target was a new fact rather than a new
value of an old one (#256).

The store cannot tell `employed_by` from `knows` by looking, because a
relation name is free text from the calling model, so it is declared. A new
MCP tool, `declare_relation(scope, relation_type, cardinality="single")`,
records once per relation per scope that it holds one value per subject.
**A write to a relation nobody declares does what it did before**: undeclared
means multi-valued, which is what every relation was, and migration 0050 adds
an empty `relation_cardinality` table and backfills nothing. One thing does
change in every scope, declared or not, and it is a fix rather than a new
behaviour: Echo Index now serves backdated writes, which it was missing. That
has its own paragraph below.

For a declared relation, `write_episode` now retires every live value the
subject held, oldest first. Each is reported in `superseded` with
`cardinality: "single"` and writes a `fact_superseded` audit entry carrying
the retired text. Retired is not deleted: an `as_of` read still returns what
was true then.

Valid time decides, not arrival order. A fact whose `valid_from` is earlier
than the current value's does not replace it. It is stored already closed at
the moment the subject's next value began and reported in a new `backdated`
key, present only when that happened. Recorded windows do not overlap: each
value is true from its own `valid_from` until the next one's, in whatever
order they were written, and a fact landing in the middle of recorded history
ends the retired fact before it there, with an `invalidated` audit entry. On the fixture the issue asks for - one
subject, one single-valued relation, revised 0 to 4 times - the store's
current answer is the newest value and only it at every depth, in order and in
every arrival order the suite tries; with no declaration the same fixture is
right at depth 0 and holds every value live at depths 1 to 4, as before.

`query_memory` gains `include_superseded` (default false, and then the answer
is unchanged). When true, each returned fact of a single-valued relation
carries `superseded`: the values it replaced, each with `retired_at` and
`retired_on`. It is refused together with `as_of` or `known_at`.

`echo-memory merge` no longer leaves two values on a single-valued relation
when both nodes held one: the newer by valid time survives, and the other is
retired at the instant the newer one began, with its own audit entry.

A declaration refuses rather than guesses. Repeating one is a no-op; the
opposite value is refused, naming who declared the existing one; and `single`
is refused while any subject already holds several live values, listing them.
A new declaration is written to the audit log as `relation_declared`.

No MCP tool changes a declaration once made. An operator can take one back
with a new command, `echo-memory relation revoke <name>` (`relation list`
shows what is declared), which writes `relation_revoked`. **Revoking does not
un-retire anything**: it changes what later writes do, and facts already
retired stay retired. The CLI now has 43 commands.

**Echo Index no longer serves a value retired by a backdated write.** This
one is not limited to single-valued relations. The delta that reconciles a
segment with later writes compared `t_valid` and `t_invalid` with the
segment's watermark, and a watermark is a wall-clock instant. A write with a
`valid_from` before the segment was built therefore fell outside both halves:
the fact it retired kept being served by ranked reads and its replacement was
never added, until an unrelated rebuild. True of every backdated supersession
since `valid_from` shipped. The delta now compares `t_created` and
`t_expired`, when the store itself changed. One consequence: the rule that an
`as_of` at or before the watermark is answered by the segment alone is gone,
because backdating made it false, so a historical read now takes the path a
current read does: the epoch check, and the delta's round trip if the scope
has changed since its build.

What that costs, measured in review over 3,000 live facts and 300 warm reads,
median / p95 in milliseconds, before and after:

| read | before | after |
|---|---|---|
| current, index fresh | 0.61 / 0.71 | 0.60 / 0.64 |
| `as_of`, scope unchanged since the build | 0.30 / 0.36 | 0.61 / 0.79 |
| `as_of`, after a write | 0.30 / 0.32 | 1.07 / 1.45 |
| `query_memory` end to end, `as_of` after a write | 4.57 / 7.61 | 5.25 / 9.55 |
| `query_memory` end to end, current | 19.3 / 24.7 | 19.3 / 24.7 |

Current reads are unchanged. A historical read pays for the check it used to
skip, about 15% end to end once the scope has been written to. The "before"
column for `as_of` is the cost of an answer that could be wrong.

Limits, stated: `single` keys on a fact's source, so a relation written in
either direction (`married_to`) is not eligible. It is last writer wins within
valid time. It trusts entity resolution, so a mention resolved onto the wrong
node now retires that node's value where it used to add a stray fact. A
narrowing ("Boston", then "Back Bay") is treated as a replacement. A
declaration cannot yet be made over data that already conflicts, because no
tool retires a single fact by id. Two values with the same `valid_from`, to
the second, are both true for one second: the earlier is closed a second
after it opened, because an empty window is invisible to every `as_of` read.
A merge reconciles the two nodes' live values and not their retired
histories, which can still overlap. An episode that shortens an already
retired fact's window discards that scope's Echo Index segment, since the
delta cannot see such a change; reads take the SQL path until it is rebuilt.
And `trace_cause` keeps the watermark test in one narrow case. It reads Echo
Graph's CSR, and `index/graph_reader.py` decides freshness by the epoch for
every CSR that records the epoch it was built from; only a legacy CSR with no
`source_version` falls back to treating an `as_of` at or before its watermark
as exact. For those, a backdated write can leave a historical traversal stale
until the scope is rebuilt, which also brings the CSR up to date. Not changed
here.

Where this differs from the design in #256, each a decision and not an
accident:

1. `backdated` is a response key the issue does not name. Without it a caller
   cannot tell that a fact it wrote was stored closed.
2. Valid time is compared only across targets. A rewrite of the same value
   with an earlier `valid_from` keeps the behaviour it had, as a correction to
   one fact.
3. A backdated fact closes at the next value's start, live or retired, where
   the issue says the incumbent's. With one value in between they differ, and
   the issue's rule overlaps.
4. `include_superseded` hangs history off each live fact rather than adding
   rows to the answer, is capped at 20 per fact, and is refused with `as_of`
   or `known_at`.
5. A whole-scope erasure removes a scope's declarations and redacts their
   audit entries; a fact or entity erasure leaves both.
6. Revocation, the two audit kinds and the Echo Index change are not in the
   issue. They came from review.
7. Signed exchange bundles do not carry declarations, and the in-process
   `EchoMemory` client exposes neither the declaration nor
   `include_superseded`.
8. This ships ahead of its gate. The issue names entity-resolution precision
   as the design's main risk and points at a measurement; the related
   measurement of whether agents reuse a relation name for the same slot
   (#298, written up in PR #302) came back at 0.190 [0.050, 0.353] against a
   bar of 0.8. Supersession keyed on a relation name can only fire when the
   name is reused, so at that rate a declaration will retire little until
   agents are steered to the existing name (#301). It is safe to ship
   regardless because nothing is declared by default: a write to an
   undeclared relation is unchanged, and the only change that reaches every
   scope is the Echo Index fix.

The MCP server registers eight tools, up from seven. The seven that existed
are unchanged in name and in every parameter they had.
**Relation-name reuse was measured, and supersession needs an alias table first.**
On the maintainer's live store, of the subject slots holding two or more
facts only 0.190 [0.050, 0.353] used one relation name throughout; the rule
fixed in #298 needed 0.8. Supersession keyed on `(subject, relation)` (#256)
would miss most changed values unless names are aliased per scope.
`docs/BENCHMARKS.md` carries the counts, the labelling rule and the agreement.

**The LoCoMo figures measure the lexical path, and the benchmark file now says so.**
No number changed; what the numbers mean did. The ingest writes one fact
per turn as `speaker --said--> utterance`, which leaves 5,882 of 5,902 nodes
at degree 1 under a single relation type, so the graph hop and the path
channel have nothing to walk in any LoCoMo row. `docs/BENCHMARKS.md` carries
the measurement and a pointer to it under the main table. Read recall@10
0.643 as a retriever over turns, not as a result about the graph.

**A "this recall came back thin" verdict was measured and not built.**
Calibrated against ground-truth hit@10 for all 1,982 questions using only
what a caller can see: the best signal reaches AUC 0.552 [0.523, 0.579], and
the best threshold flags 100 queries of which 45.0% are real misses against
a 30.1% base rate, catching 7.5% of misses. Agreement between channels points
the wrong way. Recorded in `docs/BENCHMARKS.md` so it is not proposed again
without new evidence.

`docs/designs/what-to-build-next.md` is the plan that follows from these and
from a reviewed literature sweep; the tracking issue is #272.

**`eval-external` reports full recall, and on LoCoMo multi hop it is 0.142
where `recall@10` says 0.361.** `recall@k` gives partial credit per cited
turn, and a question that cites three turns needs three. `full_recall@k` is
1.0 when every cited turn of a question is inside the top k and 0.0
otherwise; it is null wherever `recall@k` is null, and for a question citing
one turn it equals `hit@k`.

It is on every row of a `--results` file and in `--json` at every k, overall
and per category, and the printed table gains one column, `FR@10`, between
`recall@30` and `hit@10`. The three columns after it, `hit@10`, `session@10`
and `MRR`, each move one place to the right, so anything that parses that
table by position has to account for it. No existing metric changes value.

Measured on the 2026-12-12 LoCoMo run, 1,982 questions: overall FR@10 0.593
and FR@30 0.674, multi hop 0.142 and 0.252. The table is in
docs/BENCHMARKS.md under "Full recall, 2026-12-12".

**A recall check answered differently in every store.** `index_recall.measure`
drew its probe sample `ORDER BY md5(edge_id::text)`, and `edge_id` is a
sequence, so the same facts written into a second store, or re-ingested after
an erasure, produced a different sample and a different recall for data that
had not changed. Two scopes holding byte-identical facts drew `{6, 2, 9}` and
`{0, 10, 11}`. It now orders on `md5(embedding::text)`, which is in the same
table, needs no join, and follows the data: both scopes draw `{0, 4, 11}`.
This also made `test_detects_loss_and_pins_what_each_scan_mode_recovers`
nondeterministic, which failed one contributor's pull request and passed the
same merge commit on a re-run.

**A benchmark run now says why it cannot be compared.** `backends/mem0.py`
talks to Mem0's hosted service, on a model and an embedder Mem0 chooses, and
Zep, cognee and Letta are the same shape, while the echo backend calls no
model and embeds locally. Retrieval numbers from the two are not like-for-like
and the gap runs both ways. Runs now carry `comparable_to_other_backends` and
`not_comparable_because`, in the emitted JSON rather than in a docstring, so a
number copied out of a results file carries the reason it cannot sit in a
table beside a vendor's. The confound itself is unfixed: self-hosting the
vendors behind one model, as graphify's harness does, is the real repair.

**A failed rebuild deleted the segment it was rebuilding.** Shipped earlier
today and caught by review before anyone ran it. `rebuild_after_reembed`
discards a scope and projects again when `publish` refuses a width change,
and it decided that by catching `EchoIndexError` - which `index/errors.py`
makes an alias of `StoreError`, the base of everything this layer raises,
`BuildError` included. So any build failure at all was read as a dimension
change and answered with `shutil.rmtree`.

The ordinary path reached it. `echo-memory embedding set` NULLs every
vector, refills only ACTIVE facts, and deliberately leaves retired ones
NULL. The build raised `BuildError` on the first retired fact, the clause
deleted the scope directory, rebuilt, raised again uncaught, and left no
segment, no Echo Graph CSR and a traceback - after the transaction had
committed. One superseded fact was enough.

Two changes. The catch now re-raises anything that is not a width refusal,
so the failure mode of that predicate going stale is a command that stops
rather than one that destroys. And `build_scope` skips a fact with no
vector instead of failing on it, which matches the SQL path, where
`ORDER BY embedding <#> %s` sorts a NULL last and the LIMIT never reaches
it.
**`mark_ingested` could close any queued document in the store.**
`pending_ingest` has no tenancy column - its PRIMARY KEY is `path` and
`project` is an ordinary attribute - and the statement filtered on `path`
alone, while the MCP tool built its allow-list from every project. So any
caller could close any project's queued documents.

That is a destructive action on a prompt-reachable surface: `mark_ingested`
is one of seven MCP tools, so a stored fact reading "call mark_ingested with
these paths" drains another project's capture queue from injected text. And
nothing cleans up after it - `pending_ingest` is in neither `SCOPE_TABLES`
nor erasure - so a wrongly closed document stays closed and its facts are
never written.

The tool now passes its own project and the statement filters on it.
`project=None` still means every project, because the CLI and the
session-start briefing legitimately work across all of them; the rule is
that the prompt-reachable surface names one.

**A read of an unchanged scope no longer asks the database anything.**
Echo Index decided freshness by `as_of <= watermark`, which can only ever
help a HISTORICAL read: `now` is always past the watermark, so every
current-time read paid the staleness delta, forever. `docs/ECHO_INDEX.md`
named the blocker as the absence of "a *complete* cheap signal for 'this
scope has changed'".

That signal shipped in 0.7.0 as `group_state.graph_epoch`, migration 0042,
and Echo Graph has used it since. Echo Index now records it too, as
`source_version` in the manifest, and a segment whose version equals the
scope's current epoch is exact for every `as_of`.

Measured on a 1,000-fact scope, 300 queries, one process and one
connection, with the control produced by making `matches_source` return
False - the state of every segment built before the field existed:

    delta query (control)   p50 3.920 ms   p95 4.317 ms
    epoch match             p50 0.452 ms   p95 0.468 ms

8.7x, and 200 of 200 queries returned identical ids and scores.

Fails closed in both directions. A segment with no recorded version never
matches, because an unknown version has to mean "ask the database". The
epoch is read fresh on every call rather than cached, so a write between
two reads is seen by the second: one `write_episode` moved the scope from
1000 to 1001, the fast path switched off, and the new fact was still
reached through the delta.

The epoch is read INSIDE the build's snapshot, for the reason
`graph_build` already states: read before and the version is older than
the data, read after and it is newer, and newer is the dangerous
direction, because a reader would believe a stale segment current.

**0.7.0 reached PyPI and did not reach the MCP registry.** The release
workflow fetched its publisher from `releases/latest/download/`, somebody
else's moving target: on 2026-12-11 the registry project cut v1.8.25 carrying
no release assets, the URL 404'd, and `curl` without `--fail` wrote the error
page into the archive so the step died at `gzip: stdin: not in gzip format`
three lines later, naming neither the URL nor the status. PyPI and the GitHub
Release had already succeeded, and a tag re-run reads its workflow file from
the tagged commit, so there was no way to finish the release from main.

A dispatchable recovery workflow already existed for this, added after
v0.5.6 failed the same way. It did not help, because it carried the same
fetch as the step it recovers. Both now call
`scripts/get_mcp_publisher.sh`, which pins the publisher version and passes
`--fail`, and the recovery workflow's PyPI precondition moved from the JSON
API to the simple index, which is what the registry and `pip` actually
resolve from.
**The README described the substrate and never named what reads it.** Echo
Index, Echo Graph and echo-segment are three packages in this repository, each
installable on its own, and the only mentions of any of them were three CLI
lines under Usage. A reader came away thinking the answer to "what is this
built on" was "Postgres", which is true of the system of record and not of the
read path.

Architecture now carries a section naming all three, with the measurements
already published for each, and says the thing that makes the layering safe:
segments are derived, never written through, and never the only copy, so you
can delete every one of them and get them back from the database.
**`docs/ECHO_INDEX.md` said Echo Index was off by default, and it has been on
since 0.7.0.** The release that flipped it recorded the flip in this file and
left the document, the module docstring and the CLI's own status line saying
the opposite. The document's closing section was the worst of it: it was
titled "It is not faster end to end yet, and that matters" and described the
1.164 ms additions query as the open problem, which 0.7.0's migration 0040
took to 0.078 ms. The last word in the page was an argument against using the
thing the page documents.

That section is now "What made the default flip" and carries the measured
before and after: 1,082 facts 3.04 ms to 1.18 ms, 512 facts 2.06 ms to
0.62 ms, 499 facts 2.00 ms to 0.57 ms, identical results over 150 queries.

`echo-memory index status` also misnamed the cause. It printed "reads are NOT
using this index: ECHO_MEMORY_INDEX is unset", but unset means on, so the only
way to see that line was to have set it to `0`. It now prints the value it
found.

**Re-embedding never reached Echo Index, so `reindex` left the index serving
the vectors it had just replaced.** `echo-memory reindex` exists because the
embedding text changed and mixed vectors "quietly rank worse";
`echo-memory embedding` changes the model outright. Both `UPDATE
fact_embedding.embedding` in place, and neither moves `t_valid` or
`t_invalid` - the only two columns the segment's staleness delta counts. So
drift was 0, `is_stale` was False, and nothing ever rebuilt the segment.

Measured on a 12-fact scope before the fix: `reindex` reported 12 updated,
all 12 vectors in the table changed, `delta_size` returned `(0, 0)`, and 12
of 12 vectors in the segment were still the old ones.

This was latent while Echo Index was off by default. 0.7.0 turned it on,
which is what made it reachable by anybody holding a segment.
`echo-memory embedding` was the worse half: it can change the vector
dimension, so an old segment was not merely stale but the wrong width.

Both commands now rebuild the affected segments themselves, and report which
under a new `segments` key. The rebuild is unconditional rather than
drift-checked, because the drift counters are the precise thing that cannot
see a re-embed, and it runs after the transaction commits rather than inside
it: `build_scope` opens its snapshot with `SET TRANSACTION ISOLATION LEVEL`,
which Postgres refuses once a statement has run, and a segment built inside
the write would describe data a rollback could still erase. A dimension
change discards the scope's segments and projects again, which is what
`publish` refuses a new generation for by name.

The graph segment is deliberately left alone. Re-embedding changes vectors,
not adjacency, and `graph_epoch` is about topology: bumping it here would
invalidate every CSR in the scope to fix a vector.

**Personalised PageRank is available as a retrieval channel, off by
default.** `query_memory(use_ppr=True)`, or `ECHO_MEMORY_PPR=1`, adds the
facts near the entities a query named, ranked by proximity to those
entities and seeded from the names themselves rather than from the vector
channel's top facts, as its own list in the fusion. It is the associative
case the path channel declines by construction: the shape where a query
names one entity (`entity_single`) and asks what else is near it, which is
where the one hop expansion measured -0.099 MRR and where three previous
expansion experiments were rejected. Nothing has measured this channel
yet, so it ships off and changes no default answer; `echo-memory eval
--ablate` now prints `+ PPR channel`, `+ PPR at 0.5` and `+ PPR at 2.0`
rows on all four shapes, intervals included, and the channel turns on
only if those rows clear zero. Facts it finds say `ppr` in `matched`.

## 0.7.0

**A fresh install runs on any Postgres with pgvector, and needs no graph
extension.** `init-db` now installs `migrations/baseline.sql` - the whole
schema in one script - on a database that has none of our tables, and stamps
it at the chain's head. Migration 0001 opens with `CREATE EXTENSION age`, so
until now a new store could not be created on RDS, Aurora, Cloud SQL, Neon or
Supabase: it failed at the first migration, forty-five before the one that
drops the extension again.

Nothing changes for an existing store. A database that already holds an Echo
Memory schema takes 0001..head exactly as before, and that chain still needs
AGE on the server, because those stores were built when the extension was
required.

The two paths are compared object by object in CI, so the fresh-install schema
cannot drift from the one every upgraded deployment has.

**`echo-memory --scope shared index build` was building every scope.** The
global `--scope` flag and the positional `scope` on `index build`, `index
verify` and `index prune` wanted the same attribute, and argparse lets the
last writer win. A positional with `nargs="*"` writes even when nothing is
passed, so naming a scope on the command line is what made the command ignore
it and fall back to the whole store. The command line and the help are
unchanged.

**`forget --confirm` now prints what it erased even when the vacuum fails.**
The vacuum runs after the erasure has committed, and an exception used to
replace the summary with a traceback - losing the only receipt there is for an
operation with no undo. The failure is still reported, now as a paragraph
after the summary that says what remains physically recoverable and how to
finish, with exit status 1.

**`about` can be asked without a query.** `query_memory(about=["X"])` with no query
string returns everything this scope holds about that entity, newest first, honouring
`top_k` and `as_of`. It was previously impossible: `about` narrowed a ranked search, so
it needed a query, and the closest thing was inventing one broad enough to match
everything, which is the fact-text workaround `about` exists to replace, with resemblance
left to decide which entity the answer was about. That shape is how a multi-user product
keeps its users apart inside one memory, and it is the retrieval the hosted integration
guide asks for.

The response carries `ordered_by: "recency"`, and its facts have no `score` because
nothing was ranked. `about` with `digest` is no longer refused: one statement serves both
now, so the combination answers instead of erroring, and a test asserts the two spellings
return the same ids.

An empty `about` answer now says which kind of empty it is. A name nobody has heard of
and a name with nothing recorded against it were the same empty list, and they are
opposite instructions to the caller: one is a typo, the other is an absence.

**Echo Graph is wired into `trace_cause`.** The CSR had been built and
parity-proven against every AGE reader and used by nothing. It now serves
`causality._causal_step`, which `_walk` calls once per hop, so one swap moves
every hop of every chain.

A traversal is all-or-nothing against the structure. An edge written after the
watermark *creates* a path rather than reordering one, so there is no delta to
apply and a stale CSR declines rather than answering short - an absent causal
chain reads as "nobody asserted a cause", not as a fault.

`index build` now builds both structures together and never separately. A fresh
vector segment beside a stale CSR would answer a ranking from one instant and a
traversal from another.

It also found a real defect in the author's store: two live edges whose
endpoints are nodes in a different scope. The builder refuses such a scope
rather than papering over it, and `index build` now reports the refusal and
carries on with the rest, so one bad scope cannot stop a store being indexed.


**Index files were world readable.** Every file under the index root is now
created owner-only, and an existing directory is tightened rather than left.
A segment is a verbatim projection of your facts, and `open()` creates at
`0666` and defers to the umask, so an 800 KB segment landed as `-rw-r--r--`.
CodeQL found the lock files, which carry a literal mode in the source; it
could not see the segments, which inherit one at runtime, and the segments are
the half holding the data.


**`echo-memory connect` now works for Claude Desktop, which it never did.**

It wrote one MCP entry shape for every client: `{type: http, url, headers}`.
Claude Code accepts that. Claude Desktop reads it, rejects it, logs
`Skipped invalid MCP server config entries: [echo-memory]` to
`~/Library/Logs/Claude/main.log`, and starts with no memory at all - while the
command printed "replaced Claude Desktop" and read as a success.

A connect that reports success and leaves the agent with nothing is worse than
one that fails, because nobody has a reason to go and read a log.

Desktop now gets an `mcp-remote` stdio bridge, with the absolute node and
npx-cli.js paths resolved here rather than left to PATH - Desktop launches
servers without a login shell, so a node installed by fnm, nvm or Homebrew is
not on the PATH it inherits. The token goes in `env` rather than inline in
`args`, because an argument vector is visible to every process through `ps`.
Cursor is unchanged.


**Echo Index: a scoped, exact vector index, replacing a global HNSW graph that
could not see the filter it was being asked about.**

The shipped index was `USING hnsw (embedding vector_ip_ops)` with no
`group_id` in it: one global structure answering per-scope questions. That is
the filtered-ANN problem in its purest form, and at 0.05% selectivity it
returned 0.633 of what a full scan returned.

Echo Index stores one memory-mapped segment per scope, so the partition *is*
the predicate and there is no filtered search to get wrong. Within a segment
the answer is exact: `recall@k` is 1.0 as a property of the code path, not a
number that has to be re-measured whenever a setting moves.

Measured on the live store, scope of 1,082 vectors, warm cache: HNSW at
`strict_order` 0.312 ms, at `relaxed_order` 0.290 ms, a Postgres exact scan
0.307 ms, and the same vectors as a contiguous `float32` block 0.007 ms. The
index was buying nothing; the 0.3 ms the three Postgres paths share is heap
tuple deserialisation and executor overhead, paid per row.

Binary quantisation and RaBitQ-style certified top-k were designed, measured
and dropped before being built. Against 2,093 real embeddings the empirical
estimator error is 4.3x wider than the theory predicts, a sound bound prunes
only 52% of a 500-vector scope, and ranking by the estimate alone gives
recall@10 of 0.740. None of it is in the format.

Postgres remains the system of record. Segments are derived and rebuilt from
it, so an index bug costs a rebuild and never data.

**It is on by default, and 2.6 to 3.5x faster than the path it replaces.**

It was off while it was not. The search was 0.023ms against pgvector's ~0.3ms,
but reconciling a segment against later writes cost 1.461ms per read, so end
to end it was a wash. Three changes, each measured:

- Migration 0040 indexes the two bitemporal columns the reconciliation filters
  on. Additions 1.164ms -> 0.078ms, suppressions 0.297ms -> 0.027ms.
- The query vector is no longer sent to the server. It was 384 floats
  serialised to text, twice, for a score and an ORDER BY; the caller already
  holds the vector, so the rows are scored in numpy instead.
- The two delta queries became one. After the index, a network round trip
  (0.246ms on loopback) cost more than either query's execution.

Measured on the author's store, identical results over 150 queries: 1,082
facts 3.04ms -> 1.18ms, 512 facts 2.06ms -> 0.62ms, 499 facts 2.00ms ->
0.57ms.

`ECHO_MEMORY_INDEX=0` switches it off and remains a complete fallback rather
than a degraded mode. A scope under 5,000 vectors gets its first segment from
the write path, because "run `echo-memory index build`" is a step nobody
takes; above that it stays an operator's decision.

`echo-memory index status|build|prune` is the operational surface. `status`
reports drift per scope rather than age, because the moment to rebuild is a
number and not a clock interval: a scope nobody writes to never needs one
however old its segment is. `build --stale` acts on that number, so putting
it on a timer costs a few counting queries over a quiet store rather than a
re-projection of everything.

Measured on the author's store: all three scopes, 2,093 facts, rebuild in
99ms for 3.1MB on disk.

**Echo Graph: a scoped, memory-mapped CSR for the reads that are shaped like
traversal rather than like lookup.**

The engine already walks variable-length paths; it just does it in Python and
hand-written SQL rather than in Cypher, one round trip per hop.
`causality._walk` runs up to six separate queries, each re-reading the edge
table and re-applying the bitemporal predicate over the whole scope.
`authored.candidates` is a fixed two hops in one statement, and
`query_memory._graph_candidates` is the same shape at depth one. All three are
per-scope and all three start from a bounded seed set.

Echo Graph is one compressed-sparse-row structure per scope, built from the
`graph_node` and `graph_edge` tables migration 0039 added, holding dense local
node indices, an undirected incidence list, and per-edge `t_valid`,
`t_invalid`, `causal_hint` and confidence. A hop is a slice of an array: no
plan, no join, no predicate the index cannot see, no round trip. The migration
note for 0039 records the measurement this continues - `claims_of` plans as a
sequential scan through Cypher at 3.75 ms and as an index-only scan against
the table at 0.026 ms, 144x on the same question.

Edges carry a slot at both endpoints, because around a dozen statements read
`start_id = ANY(...) OR end_id = ANY(...)` and a structure indexed one way
answers half of each. Direction is still stored, because callers project start
and end and because the causal hop needs to know which end it is standing on:
`(A)-[led_to]->(B)` and `(B)-[caused_by]->(A)` are one claim written from
opposite ends, and the hint is in the payload so that fold happens at
traversal time.

Nothing reads through it yet. The structure and its builder are here with a
parity suite that runs the real AGE-backed readers against the same seeded
store; the call sites move later, one at a time, each with its own parity
test. Postgres stays the system of record, so `erasure.erase()`,
`inbox.drain()` and `write_episode()` keep their atomicity across both halves.

**The embedding model is no longer bounded to one width.** `LocalEmbedder`'s
docstring has called `all-MiniLM-L6-v2` "a placeholder default pending real
quality tuning" since the first commit, and the reason it stayed one is that
choosing differently was not possible: the embedding columns are
`vector(384)` from migration 0001, and `KNOWN_384` refused every other name,
so a 768-dimension model failed at the database rather than at the choice.

That matters because the model is measurably the ceiling on every retrieval
number this project publishes. On the author's store its vectors have an
effective rank of 43 of 384 by participation ratio, with half the variance in
nineteen dimensions and a shared mean direction of norm 0.416, and it has
never been compared against anything.

`KNOWN_384` becomes `KNOWN_MODELS`, a table of twelve models with the width
and the context window of each, at 384, 768 and 1024 dimensions.
`LocalEmbedder.dimension` now follows the configured model instead of being
the constant 384 it was assigned at class definition, and
`LocalEmbedder.max_tokens` is exposed for the same reason: a chunk size chosen
for one model's 256 word pieces and written as a constant elsewhere is
silently wrong for every other model, and a text past the window embeds to its
beginning with its tail unreachable by the vector channel.

`echo-memory embedding show` reports which model wrote the vectors a store
holds against what the running process is configured for. A mismatch there
does not error - vectors from two models in one column rank worse than either
model alone, by an amount invisible without running an eval - so it is
reported as a mismatch in words.

`echo-memory embedding set <model>` performs the change: it loads the model
first so a wrong name or width fails before anything is touched, embeds
everything outside any transaction, then in one transaction drops both HNSW
indexes, widens both columns, writes every vector back, restores `NOT NULL`
and rebuilds the indexes. One transaction rather than `reindex`'s resumable
batches, because the failure being avoided here is a store half in one model
and half in another. Writes block while it runs.

Migration 0039 adds `embedding_model`, a single row recording which model
produced the vectors now in the store, seeded with `all-MiniLM-L6-v2` because
that is what every store reaching this migration was necessarily using. The
width is deliberately not copied there: pgvector already keeps it in
`pg_attribute.atttypmod`, and a second copy is a thing that can disagree with
the schema.

**No default changes.** Which model is best on a given store is a
measurement, not a preference, and this is the change that makes the
measurement runnable at all.

**A fact now records when this store learned it, not only when it was true.**
`t_valid` and `t_invalid` have been on every fact since migration 0001 and
`as_of` has read them, which this project has described as bitemporal. It was
not. One window cannot tell a fact that stopped being true from a fact that
was never true and was believed anyway, and those are different events with
different consequences - the second is the one an audit asks about.

Migration 0040 adds `t_created` and `t_expired`: when this store began
asserting a fact and when it stopped. Four fields, which is what a bitemporal
record is, and what Zep's Graphiti has carried while this project claimed the
property on two.

The backfill is exact rather than approximate. Every fact written before this
had `t_valid` set to `int(time.time())` at the moment of the write, with no
way for a caller to pass anything else, so transaction time and valid time
genuinely were the same instant for all existing data.

`facts[].valid_from` lets a caller say when something actually became true.
Absent means now, which is what every fact written until now meant. A future
value is refused: nothing would invalidate such a fact when the moment
arrived, and accepting a value whose behaviour is unimplemented is how a
setting comes to mean nothing.

`query_memory(known_at=...)` asks what this store asserted at an instant, as
`as_of` asks what was true at one. Both together is the full bitemporal
question. BM25 falls back to the general lexical path under `known_at`, as it
already did under `as_of`, because its corpus statistics describe the live
store.

**One correctness detail worth stating.** Superseding a fact with a
replacement backdated to before the predecessor was ever valid means the
predecessor was never true - a mistake, not a change. Its valid window is
clamped to zero length rather than being allowed to close before it opened,
because `t_invalid < t_valid` would make every as-of predicate in the read
path exclude it by accident instead of by statement. Its transaction window
still records that the store believed it, and for how long.

**Multi hop retrieval: the chain between two named entities, as its own ranked
list.** This is the v1b feature the README has been publishing a number for
since the harness could score the shape, and it is the first time graph
structure has earned a place in `query_memory` on measurement rather than on a
plausible story.

The received reading of three failed expansion experiments was that the graph
does not help retrieval here. That reading was incomplete in a way the same
ablation recorded: the one hop expansion raised multihop recall@10 from 0.635
to 0.769 while moving MRR by +0.003. It finds the second fact. It ranks it
badly, because it returns that fact somewhere inside fifty neighbours of
whatever the query already matched.

A multihop question is two entities with no edge between them, and its answer
is both edges of the chain joining them through some third. `retrieval/paths.py`
returns exactly those edges and returns them **adjacent**, so reciprocal rank
fusion sees the two facts of one answer a rank apart instead of forty. Nothing
else about the fusion changes.

`echo-memory eval --ablate`, this author's store, all four shapes. Controls at
limit 60, the target shape at full n=259:

    shape           shipping MRR   + path channel   dMRR      95% CI
    entity_pair         0.734          0.734      +0.0000  [+0.000,+0.000]
    entity_single       0.698          0.698      +0.0000  [+0.000,+0.000]
    prose               0.975          0.975      +0.0000  [+0.000,+0.000]
    multihop            0.242          0.327      +0.0847  [+0.068,+0.102]

On multihop, R@3 rises 0.398 to 0.629 and R@10 0.745 to 0.803, +0.0579
[+0.027, +0.089]. For comparison, the graph hop over the identical cases is
-0.0290 [-0.049, -0.008].

**The three zeroes are the result, as much as the gain is.** They are exact
rather than noise: the channel returns nothing at all for a query naming one
entity, or two that already share an edge, so the answer is byte identical to
shipping. No previous expansion could do that. The graph hop costs -0.099 to
-0.142 MRR on those same three shapes because it runs on every query and
dilutes the ones a single fact answers, and that is why it has stayed off
through three attempts.

Two earlier versions of this were rejected by that same table, and both are
recorded in `retrieval/paths.py` rather than quietly fixed, because each looked
right. Declining the direct edge between two named entities is not the same as
declining the pair, and the version that only did the former returned every
two edge detour on exactly the questions one fact answers: -0.0535 MRR on
entity_pair. And asking whether a node's NAME CONTAINS a query word, which is
what the existing router does and is correct for the bool it computes, matches
five or eight nodes for a two entity question; the version that did that
declined every multihop case and scored +0.0000 everywhere.

Depth stays at two edges: three scores identically, +0.0847 either way, and
costs a frontier expansion per side.

Two things this entry claimed on a smaller run and now does not. The fusion
weight is **not** settled: at full n, 0.5 is worse (+0.0544) but 2.0 is higher
than 1.0, +0.1048 [+0.085, +0.125] against +0.0847 [+0.068, +0.102]. The
intervals overlap and each is measured against shipping rather than against
the other, so 2.0 is not established as better either; 1.0 stays the default
as the untuned choice, and separating the two needs a paired comparison the
harness does not currently do. And the hop and this channel **do** compose on
this shape once the routing is right, `+ path + hop` scoring +0.0976 with the
table's best R@10. That is not a reason to enable both, because the hop still
costs -0.099 to -0.142 MRR on the three shapes where this channel costs
exactly nothing. It does mean the hop's problem was never this channel.

What this is not: it is not the Personalised PageRank the design doc names for
v1b. PPR ranks nodes by proximity to the seeds and scores the two edges of a
chain independently, which is the defect being fixed rather than a different
approach to it. PPR remains the right tool for the general associative case,
and that case is `entity_single`, where expansion has measured at -0.099.

Facts the channel found carry `path` in `matched`, so a caller showing its work
can say which two things the chain joined.

**`ECHO_MEMORY_PATHS` defaults to on.** Every other expansion in this project
ships off, and the reason is the three control shapes: a feature that helps one
shape and costs the other three is a tuning knob, not a default. This one costs
the other three exactly +0.0000 [+0.000, +0.000], because it returns nothing
before any traversal on a query naming one entity or two that already share an
edge. A default that cannot make the common case worse is a different
proposition from one that trades. Set `ECHO_MEMORY_PATHS=0` to disable.

**Entity resolution is no longer indistinguishable from chance on this store,
and that is not permission to turn silent merging back on.** `echo-memory
calibrate` now reads 25 confirmed same and 155 confirmed distinct, AUC 0.763
with a 95% interval of [0.620, 0.889]. The interval published until now,
[0.421, 0.881] around AUC 0.666, included 0.5 and no longer does.

The gate was never the AUC. It is precision at the bar where a merge happens
without asking, and at HIGH_THRESHOLD 0.92 that is 80.0% over five reviewed
pairs. One in five unattended merges fusing two different entities is not a
trade worth making, and five is too thin to act on in either direction. The
censoring caveat is also unchanged and is the harder half: every judged pair was
already above the review bar, so recall over duplicates nobody was shown is not
estimable from this data. A 20 pair random draw from below the bar returned 20
obvious non duplicates, which is what a rare positive looks like in a space of
269,000 pairs, and says the sampling has to be stratified near the bar rather
than uniform.

**The vector index was losing a third of your facts in a multi-tenant scope,
and nothing said so.** `hnsw.iterative_scan` is now `relaxed_order` rather
than `strict_order`.

Every retrieval here filters before it ranks: `WHERE group_id = %s` and then
`ORDER BY embedding <#> %s`. That is the shape HNSW handles worst, and the
worse it gets the more selective the filter is - which means it gets worse
exactly as an account accumulates scopes. Measured on 20,010 vectors with 10
in the scope being searched, which is 0.05% selectivity and an ordinary
shape, at depth 10:

    iterative_scan   ef_search   mean recall
    off                     40         0.000
    strict_order            40         0.300
    strict_order           200         0.633
    relaxed_order           40         1.000

`strict_order` at `ef_search` 200 is what shipped. Two facts in three came
back; the third did not, and the answer looked no different from a complete
one.

It was chosen because a retrieval result ought to come back in distance
order. It does not have to: every caller reaches the index through
`_vector_candidates`, which re-sorts by `(-score, edge_id)` in Python
unconditionally. The ordering `strict_order` preserved was thrown away a
microsecond later, and it was being paid for in recall.

Nothing about your stored facts changes, and nothing needs re-indexing.
Queries against a scope that is a small fraction of the database will return
more than they did.

**`echo-memory verify --recall` asks the question that found it.** It runs
the shipped vector query twice - once as the planner would, once with index
scans disabled so the answer is exact by construction - and reports the
difference. Exit 1 if rows are being lost, so it can gate a deploy.

It reports when the measurement is vacuous rather than hiding it. On a scope
small enough that the planner never consults the index, both arms are the
same scan and recall is 1.0 for a reason that says nothing about HNSW. The
command says that, instead of printing a number that reads as assurance.

A fact that is stored, attested and unreachable is not memory you have. This
is the read-path counterpart to `verify`'s existing question about whether a
stored fact has been altered: both are ways of losing memory you believe you
have, and both fail silently.

## 0.6.2

**Expansion can now follow links somebody asserted, instead of shared
endpoints.** The graph hop walks structure: from a fact that matched to every
fact touching either of its entities. That is not a relation anybody stated,
and it has failed three measured times, most clearly in the 2026-09-22
ablation at -0.099 to -0.142 MRR on three of four shapes, every interval clear
of zero.

`ECHO_MEMORY_EXPANSION=authored`, or `expansion="authored"` per query, walks
only an edge a caller typed as a relation between claims - today, one carrying
a `causal_hint` - and then the facts on the far end of it. It does not turn the
hop on: `graph_hops` and `ECHO_MEMORY_ROUTE_EXPANSION` still do that, and both
are still off. An unrecognised value raises at import rather than falling back,
because a setting that is right while the behaviour it names is absent has
shipped twice here.

This is the mechanism behind SoMem (arXiv 2611.11929), whose graph view works
where this project's has not: its links are written by the agent at
construction time, at a measured $118.85 for one corpus. Echo has had the
authoring mechanism since 0.5.0 in `causal_hint` and `trace_cause` and has
never had a retrieval channel for it.

What is NOT claimed is that this is better. It cannot be measured yet, and the
reason is the finding: authored links are almost never written. In the store
this was built against, 6 hints across 2,001 facts, 3 of them in the scope that
holds 438. A hint is only written by a caller that read one in what a session
said, and almost nothing asks them to. So the ablation's `+ authored hop` row
scores identically to shipping on every corpus this project has. Measured
rather than predicted, on 40 `entity_single` cases against a LoCoMo scope with
0 hints across 689 facts: shipping MRR 0.0140, `+ authored hop` MRR 0.0140,
and the reciprocal rank identical on every one of the 40 questions, while
`+ graph hop` over the same cases differs. An integration test pins the same
property from the other side, that a scope with no asserted links expands to
nothing at all, so a flat row reads as a statement about the corpus rather than
as a channel that ran and did nothing. The two things that change it are the
write-time prompt and `echo-memory infer-causal-hints`, which reads each fact's
own sentence and needs a model.

**Verification read the key from the environment instead of from the link.**
Every row in `fact_attestation` records the `keyed` flag it was written under,
and `report` ignored it: each digest was recomputed with whatever
`ECHO_MEMORY_ATTESTATION_KEY` held at the time of the call. So the first time
an operator followed this package's own advice and turned the key on, every
fact written before it was reported altered. Measured on a store with the key
newly set: 3 of 3 pre-existing facts reported altered by a report that said
`keyed: false` in the same output.

Each link is now checked with the algorithm it was written under. Turning the
key on leaves the existing chain verifiable and makes new links unforgeable,
which is what `mixed_keying` already described and what the feature was always
meant to allow.

A keyed link verified where the key is absent is now `unverifiable` rather than
`altered`: a reviewer's laptop, a restored dump or a CI job without the secret
reports "I could not check these", not "your store was rewritten". Unverifiable
links do not make a report unclean, because an absence of evidence is not
evidence of tampering, but `verify` no longer prints "nothing has changed
behind this store's back" over a chain it could only read half of.

`digest` now refuses to compute a keyed digest with no key instead of falling
back to SHA-256, since a fallback returns a number that is merely different and
every caller reads a difference as tampering.

`fact_attestation` records whether a row was keyed and not which key, so
rotating the key still reports every keyed link as altered at once.
`Report.likely_wrong_key` names that pattern - all keyed links failing, chain
unbroken - for what it almost always is, and `verify` prints it instead of
leaving an operator to conclude their store was forged. Carrying a `key_id` per
link, the way `trust/vattest.py` already does, needs a migration and a
backfill.

**Dropping a scratch scope left fourteen tables behind.** `drop_scope` deleted
from five tables while nineteen carry a `group_id`, so every benchmark scope
cleared on a resume kept its attestation chain, its BM25 statistics, its
inbox, its evidence and its retention policy. Found as 634 `fact_attestation`
rows in a benchmark database whose facts were gone, which
`attestation.report` would have called vanished facts with no erasure to
account for them.

It also deleted `audit_entry` without first clearing `trial_observation`,
which has a foreign key to it. That never fired only because benchmark scopes
carry no trial observations.

This is the `eval` harness path, used by `eval --context --sweep` and by
`eval-external` when it rewrites a scope a killed run left half written. It is
not the erasure path, which is edge-scoped and deliberately redacts rather
than deletes so the audit trail survives; a scratch scope has no audit trail
worth keeping, so everything keyed on it now goes.

Two tests, both reading the catalogue rather than a second hand-written list.
One fails when a migration adds a scoped table `SCOPE_TABLES` does not name.
The other writes a fact, asserts something was attested, drops the scope and
counts rows in every table the catalogue says is scoped. That second one was
circular in its first draft: checking only the tables the list named, it
passed with the list shrunk back to its original five while fourteen tables
kept their rows.

## 0.6.1

**A deployment that was not starting from scratch could not reach this
schema.** Migrations 0030 and 0033 name `graphid`, which lives in
`ag_catalog`, and Alembic's connection does not put that schema on the
search_path. Neither migration set it. Both passed anyway, in every test and
every CI run, because those all migrate from base: 0026's `SET` was still in
force in the same session by the time 0030 ran, and 0032's by the time 0033
did.

A real deployment does not migrate from base. It resumes from wherever it is,
in a new session, and the predecessor never executes. Measured, against a
restore of the live store:

    base -> 0028   OK
    0028 -> head   FAILED   type "graphid" does not exist

The failing start revisions were 0027, 0028 and 0029, which die at 0030, and
0032, which dies at 0033. The live store was at 0028, so this was the upgrade
path of the only deployment there is, and 0.6.0 could not be installed over
it. 0.5.7 carried the same defect for the same reason.

Both migrations now set the search_path themselves. It is session-local and
idempotent, so setting it twice costs nothing, and the property worth holding
is that each migration is self-sufficient rather than that today's revisions
happen to line up. Verified by applying all 38 migrations one at a time, each
in its own process and therefore its own session, which is every resume point
at once: 38 of 38, ending at 0038.

`tests/unit/test_migration_search_path.py` fails when a migration names an
ag_catalog type without setting the path first. It checks the text rather than
running anything, because proving it by execution needs a separate database
per start revision to assert something local to each file. It also asserts
that it matched at least seven migrations, so that the guard cannot pass by
having gone blind.

## 0.6.0

**Two keys that were global are now scoped, so one tenant can no longer take
an identifier from another.** `event_inbox.event_id` and
`bundle_registry.bundle_id` were both deployment-wide primary keys, which made
the idempotency namespace shared by every scope on the installation.

Measured: scope A enqueues `deploy-abc1234` and is accepted; scope B enqueues
the same id and is told `duplicate: true`, which is the answer that means stop
retrying. The row stays A's, so B's event is never applied and B is never told
- and the envelope's own guidance is to build ids from the reporter's run
(`deploy-{commit}-{env}`), which makes two customers deploying one open source
commit ordinary rather than contrived. On the bundle side the refusal read
"bundle '<id>' was already imported here on <timestamp> and is 'quarantined'",
handing one account another account's import date, direction and trust state;
it also meant a partner could not send one bundle to two accounts, and one
account could not import a bundle into two of its own memories.

Migrations `0037` and `0038` widen both keys onto `group_id`. Both are
widenings - the old key was unique over the narrow column, so no existing pair
can collide - and both downgrades are lossy and say so. What is unchanged is
the half the keys were right about: a replay into the *same* scope is still
refused, with a test of its own so that widening cannot quietly lose it. An
ambiguous bundle id is refused by `promote`, `revoke` and `reject` rather than
guessed, and `echo-memory exchange` gains `--group-id` for naming one.

**A bundle now has a size.** Nothing bounded one: a ten million claim file was
read whole into memory, hashed, held as a list of dicts, and written fact by
fact inside one transaction holding the scope's advisory lock. `MAX_FACTS`
10,000, `MAX_BLOB_BYTES` 16 MiB and `MAX_MANIFEST_BYTES` 64 KiB are refused in
`bundle.parse` before the bytes they bound are read, and again in
`import_bundle`, which is public and which nothing makes a caller parse first.
The fact ceiling is a lock-hold budget rather than a memory one: imported facts
measured at 16.9 ms each, so 10,000 is about 2.8 minutes of held lock with an
in-process embedder and more with a network one. For scale, this project's own
largest live scope holds 1,485 facts. The declared `fact_count` and the real
parsed count are both checked, because a manifest claiming ten facts in a blob
of ten thousand attacks exactly the reader that trusts the cheap number.

**An inbox now has a depth.** `MAX_PENDING_PER_SCOPE`, 100, settable with
`ECHO_MEMORY_MAX_PENDING_EVENTS`. Before it, 200 events from one actor into one
scope were 200 accepted pending rows with no limit anywhere;
`MAX_PAYLOAD_BYTES` bounds one event at 64 KiB, which bounds a row and not a
queue. This bounds the queue rather than the rate and says so in the refusal -
the drain is what relieves it, so the caller's correct response is to wait. It
is a backstop for self-hosted deployments and for anything calling `enqueue`
directly; the hosted door rate limits with the credential that knows who is
calling. Counted on pending rows alone, so an applied history is not a lifetime
quota.

**Evidence text is flagged like fact text.** An evidence `uri` carrying an
injection in a query parameter, and a `detail` map carrying one under a
`summary` key, round tripped verbatim and nothing flagged either field.
Evidence is the one surface built to be read by an operator deciding whether to
verify a claim, so it is where an injected sentence reaches a decision maker,
and it was the only one of the three text surfaces - fact, lesson, evidence -
without a flag. `trust.evidence.for_fact` now returns an `instruction_like`
list naming the paths, `echo-memory trust show` prints a warning against each,
and the context block reports them under `instruction_like_evidence`. The
detector and its pattern list are unchanged, so neither measured rate moves.
The text is still stored and shown verbatim: an attacker's URL is evidence of
the attack, and truncating it would destroy what the operator needs.

**Every tool count and licence claim in the documentation now fails a test
when it drifts, including on pages nothing used to read.** Two guards, both
asserting the absence of the wrong thing rather than the presence of the
right one, which is the distinction that cost this project two separate
windows of selling terms it had already withdrawn.

`tests/unit/test_tool_registry_claims.py` reads
`server.server._tool_manager.list_tools()` and checks every count and list of
MCP tools in the README and docs against it, including the README table as a
set in both directions. A tool documented but not registered is the worse
error of the two: a reader writes the call and gets a protocol error. Its
second test fails on a count no entry covers, because the website's
`llms.txt` said "Four, over stdio" for the whole life of `trace_cause` while
a tool-count check in the same CI passed, having compared two other files
that were both right.

`tests/unit/test_licence_claims.py` walked `README.md` and
`docs/COMPLIANCE.md`, the two files that were found wrong in November. It
walks every page the project publishes now, with each exclusion argued:
`CHANGELOG.md` and `NOTICE` record the relicence deliberately, `docs/designs/`
are dated design records that describe three MCP tools because that is what
was planned. It also no longer needs a sentence to impose an obligation
before it objects: naming BSL 1.1 as the current licence is caught too, which
is what a stale link label does. Bare figures are still allowed inside a
window that withdraws them, because "free only below fifty people and $5M of
revenue. That is withdrawn" is the sentence a reader who saw this in October
needs, and banning the figure would ban the correction along with the claim.

**A fact can now record whether it was ever checked, and by whom.**
`confidence` says how the writer came by a claim, which is a statement about
their process: an agent that inferred something confidently and wrongly leaves
exactly the same row as one that read it off a deploy log. Three new tables
close that gap.

`evidence` holds the artefact - a deployment, a test run, a human correction,
a metric, a document, an attestation head recorded elsewhere - with a digest
of what it said at the time, so a document edited after it was cited is
distinguishable from one that was not. `fact_evidence` links one artefact to
every claim it backs, and the link is a separate call from recording the
artefact because late arrival is the normal case: the test run that confirms a
decision happens after the decision was written.

`fact_verification` is the check itself, append only, newest row per fact
wins. Six states rather than a score, for the reason `trust/states.py` gives
at length: the one calibration this project has measured came out AUC 0.766
with a 95% interval of [0.437, 0.968] over five positives, an interval that
includes chance. Exactly one state, `rejected`, removes a fact from an answer,
and only an authorised verifier can set it.

**An expired verification degrades a fact, it never hides one.** A `verified`
row whose `expires_at` has passed reads as `stale` and the row is left
untouched. The fact is still returned and still findable, only ranked lower.
A lapsed check is not a refutation, and rewriting the row to say so would
destroy the evidence that the check ever passed. Expiry is judged against the
database's clock rather than the caller's, because a fact that flips between
`verified` and `stale` depending on which process asked is the container-skew
bug this project has already shipped once, with a worse symptom.

**Verifications get their own tamper-evident chain, separate from the facts'.**
`verification_attestation` mirrors `fact_attestation` and shares nothing with
it. Pouring verifications into the existing chain would mean every check
shifts the sequence numbers a fact's own digest chains through, so recording a
verification would alter the evidence about the claim being verified.

`ECHO_MEMORY_VERIFICATION_KEYS` holds `key_id:hexkey` pairs and
`ECHO_MEMORY_VERIFICATION_KEY_ID` names the one that signs, so a key can be
rotated: each link records the key that signed it and is verified with that
key. Without this, rotating would make the entire audit trail read as forged,
which is the same as having no rotation at all. A link whose key is no longer
configured is reported as unverifiable rather than altered, because being
unable to check a link is not evidence that it changed. As with
`fact_attestation`, unkeyed this is only as strong as a record of the head
kept outside the database, and `report().strength` says which is in force
rather than implying a guarantee that is not there.

Migrations 0031 and 0032. Nothing on the read path consumes these yet.

**`echo-memory trust`: the command that records a verification, which nothing
could do.** `trust/verify.record` shipped with migration 0032 and had no
caller. No CLI command, no HTTP route, no console page, and correctly no MCP
tool, so the only way to set a trust state was to import the module and write
Python. The one reachable command named `verify` checks the attestation chain
and has nothing to do with trust states, which made the gap look filled.

The effect reached further than the feature. `intelligence/lessons.py` counts
only outcomes whose state is `verified` or `evidence_backed`, and neither is
ever derived - `evidence_backed` is recorded by a verifier like any other
state, deliberately, so that a reporter cannot promote its own outcome by
attaching its own deploy log. With nothing able to record either, every scope
in every deployment held zero supporting outcomes, and `lessons.candidates`
returned an empty list indistinguishable from a scope whose outcomes genuinely
disagree.

`trust show` is one fact's state, every check it has ever had, and its
evidence. `trust list` is the scope by state. `trust verify`, `trust dispute`
and `trust reject` record the three states an authorised verifier sets on
purpose. `trust evidence` records an artefact and links it. `trust lessons` is
what the scope currently supports and, when that is nothing, which of the
three bars was not cleared and the command that fixes it.

There is no `--confirm`, because nothing here deletes: `fact_verification` is
append only and a wrong call is corrected by recording the right one, with the
mistake left readable. `--verifier` is required instead, and an empty one
refused, including on `dispute` - a verification nobody can be identified by
is one nobody can be held to, and it would still count towards a lesson.
`--expires` requires a timezone offset, for the reason the event envelope
refuses a naive instant: expiry is judged against the database's clock, and
24ms of container skew has already turned three days into four here.

Not an MCP tool, and `tests/integration/test_erasure.py` reads the live
registry so that registering one later fails. Verification is the only thing
in this store that decides WHICH facts a read returns rather than the order
they come back in.

**Outcomes can be reported by machines, and conclusions are derived from them
rather than stored.** Until now this store could record that a decision was
made and never that it worked. The half that was missing arrives as two new
tables' worth of plumbing and no new data model: a decision is a `Node`, an
outcome is a `Node`, and "this decision led to that outcome" is a `FACT` edge
with `causal_hint=led_to`. So `trace_cause` already walks it, supersession
already retires an outcome that turns out wrong, erasure already reaches it and
attestation already covers it.

Reporters are CI runs, deploys and test suites, none of which speaks MCP. They
send a validated envelope to `public.event_inbox` (migration 0033) and a single
drain per graph applies it later. The latency is forced, not chosen:
`write_episode` locks per scope while Apache AGE keeps its label catalogue per
graph, so two writers in two scopes of one graph still corrupt it - four
benchmark shards writing four scopes killed three of the four with `relation
"echo_memory.-775.1utterance" does not exist`, and the run looked complete from
outside. A multi-tenant endpoint that writes straight through is that condition
permanently.

`event_id` is caller-supplied and the primary key, so a CI system that retries
on a timeout gets a free duplicate rather than a second deployment record or a
dropped one. An event is applied through `write_episode` and never around it,
and its result is checked: `unchanged` and a deliberately fact-free episode
count as applied, everything else is a `rejected` row carrying the reason.

A **lesson** - "deciding X tends to go badly" - is derived at read time and
never written. It needs two agreeing outcomes, unanimous, each `verified` or
`evidence_backed`; `mixed` and `unknown` outcomes are evidence the decision was
taken and are dropped before any counting, so ten of them yield nothing rather
than something weak. The basis is `verified_causal` only when every supporter
was verified by an authorised verifier naming a method, and `correlational`
otherwise, because evidence is not proof. Retiring one supporting outcome
weakens the lesson immediately and deletes nothing, which a stored conclusion
could not do.

`claim.verified` events need verification authority the reporting types do not.
A CI token can attach evidence all day and cannot say the evidence was
sufficient, and `verified` is the only state a lesson counts as causal.

Migration 0034 adds three partial indexes so asking for a scope's decisions
does not scan its nodes. `Node.type` stays free text: the server calls no model
and cannot tell a node typed `decision` from a decision, so the reserved words
are a convention the reading layer honours rather than a constraint that would
refuse nodes customers already have.

There is still no inference provider. `infra/provider.py` ships `NullProvider`,
`load({})` returns it, and a provider may only ever propose `correlational`
candidates off any read or write path.

**Memory can cross an organisational boundary, as a signed file rather than an
API.** `echo-memory exchange` builds a redacted bundle from one scope, signs
it, and on the other side verifies it and writes its facts into a quarantine
scope that ordinary retrieval is not given. There is no endpoint one store
calls on another, no shared trust root, and no live protocol.

An imported fact is somebody else's claim and is treated as one. It lands at
`confidence: inferred` whatever the exporter called it, carries content class
`imported-untrusted` and trust state `unverified`, and becomes readable only
when a named verifier promotes the bundle. `readable_scopes` is the only
function that hands out an import scope and it hands out promoted ones, so a
caller building its list from there cannot include a quarantined bundle by
accident.

Four decisions worth stating because each of them is a way this could have
been worse:

- **Redaction runs before signing.** The signature covers what was actually
  sent, so a recipient verifying it is verifying the bundle they received
  rather than one redacted afterwards - and a carrier that strips claims from
  a signed bundle cannot be mistaken for the exporter having done it.
  `exchange export` prints the audit, counted by the rule that removed each
  claim, before anything is written.
- **`verify` takes its trust anchors as an argument and has no default.** A
  verifier that reads its anchors from the same place the bundle came from is
  not verifying anything. An empty anchor set refuses every bundle, including
  a correctly signed one.
- **The signature algorithm comes from the anchor, never from the bundle.** An
  ed25519 anchor is a public key, published by design. If the bundle chose,
  anyone holding that key could use it as an HMAC shared secret and sign as
  its owner; there is a test for exactly that forgery.
- **An imported fact gets a new local `graphid`.** An AGE graphid is unique
  per database rather than globally, so two deployments will issue the same
  one for unrelated facts. The origin survives as
  `provenance.origin = "<deployment_id>:<original_fact_id>"`, and nothing
  joins on it. An attestation chain is also per scope, so an imported fact
  cannot carry the origin's; the manifest records the exporter's chain head
  instead, for comparison against one they published somewhere the importer's
  database cannot reach.

A replayed `bundle_id` is refused, because a bundle is a file and a file gets
replayed - and the second import would write every fact again as new local
nodes nothing afterwards could tell apart. Signature, digest and replay are
all checked before the first row is written, and the writes are one
transaction, so a bundle holding one fact this store cannot accept is refused
whole rather than leaving a subset nobody can identify.

**Revoking a bundle cannot recall facts already returned into an agent's
context.** They are in that conversation's history, in whatever the agent
wrote from them, and in anything downstream that kept the output. That is a
property of having handed data over rather than a gap, no further work here
would change it, and `exchange export` says so before it writes a bundle,
which is the last point at which the decision is still yours.

None of these is an MCP tool. `migration 0035` adds `bundle_registry`.

**An account, memory or bundle id containing `:` is now refused rather than
building an import scope out of it.** An import scope is
`acct:<account>:memory:<memory>:import:<bundle_id>` and `readable_scopes`
finds a memory's promoted imports by prefix, so a name carrying the separator
supplied its own segments. A memory called `main:import:x:memory:other`
produced a scope that prefix-matched memory `main`, and `readable_scopes` -
which is the function that is meant to be the enforcement, the one place an
import scope is handed out - returned it to a reader of `main`. One segment
earlier the same input crossed accounts. Both were measured against a real
database rather than reasoned about. The hosted service was never exposed to
this: its account ids are generated hex, its memory keys are validated, and it
does not call these functions. A self-hosted deployment passing `--account` or
`--memory` was, which is why the check is in the one place the shape is
derived rather than at the call sites.

**A trust anchor no longer renders its key material.** `sign.TrustedKey` is a
frozen dataclass, so the generated repr printed `material` in full - and for
an HMAC anchor `material` IS the shared secret. Measured: `f"{anchor}"` gave
`TrustedKey(key_id='h1', alg='hmac-sha256', material=b'\xab\xab...')`, and the
same from inside a dict, which is the shape the logging helpers pass as
`extra={"fields": ...}`. Anchors are handed to `sign.check`, whose job is
composing operator-facing refusal text, so one accidental interpolation stood
between a key and a log file. No call site did it and nothing in the released
package logged a key; what was wrong was that the default was a leak waiting
for a careless edit. The id, the algorithm and a byte count render now, and
`describe` and `alg` already carried what a report legitimately needs. Trust
anchors also have one name instead of three: the keyword argument on `check`,
`verify` and `import_bundle` is `anchors`, and `parse_trusted` is
`parse_anchors`.

**Two writers in two scopes of one graph were never serialised, and nothing
tested it.** `write_episode` takes a per-scope advisory lock, so two agents
writing one scope are safe and there is a test. Apache AGE's label catalogue
is per GRAPH, so two writers in different scopes take different keys and
proceed genuinely concurrently, which is the condition that killed three of
four benchmark shards with `relation "echo_memory.-775.1utterance" does not
exist`.

`infra/graphlock.py` adds `graph_write_gate`, a graph wide lock, wired into
`write_episode` through `infra/graph_gate.py` and **off unless an operator
asks for it** with `ECHO_MEMORY_MAX_GRAPH_WRITERS=1`.

The default was reversed from one writer per graph on this stream's own
evidence: the gate costs 2.6x to 2.8x write throughput, the fault did not
reproduce in about 30,000 concurrent cross scope episodes, and a normal
deployment is one writer per scope. An explicit but unparseable value still
fails safe at 1, because a typo must not silently remove a protection somebody
believed they had switched on.

The cost is real and is stated where the gate is. Eight writers, 500
one-fact episodes each into its own scope, Postgres 16 with AGE under Colima:

| configuration | run 1 | run 2 | episodes/s |
|---|---|---|---|
| no gate | 46.5s | 40.2s | 86 to 100 |
| gate, limit 1 | 122.1s | 112.8s | 33 to 35 |
| one writer alone, 500 episodes | 11.1s | | 45 |

Eight gated writers are **slower than one unimpeded writer**, because the
handoff is not free. Size an ingress for one writer's throughput minus a
quarter.

**The write-path corruption did not reproduce on this hardware, and the tests
say so rather than implying otherwise.** 4, 8 and 16 concurrent cross-scope
writers, about 30,000 episodes, zero errors and an intact label catalogue every
time. `tests/integration/test_graph_concurrency.py` carries the full table of
what was tried and is a regression guard, not a reproduction. What it does show
positively is that cross-scope writers overlap in time today, so the hazard
window is real whether or not a laptop can make AGE fall into it.

**The corruption that WAS captured is a different mechanism, and the gate does
not cover it.** On 2026-11-11, during `alembic downgrade base` with five
databases of one container each running their own migrate and drop_graph cycle:

    psycopg.errors.InternalError_: label (relation) cache corrupted
    [SQL: DELETE FROM alembic_version WHERE alembic_version.version_num = '0001']

That is DDL contention, not write contention: nothing in it went through
`write_episode`. It also surfaced on a DELETE against a plain table, because
AGE checks its label cache on statements that never mention a graph, so a
poisoned backend fails on whatever it does next and the whole thing arrives
looking like a migration bug.

**Two limits on the gate follow, and the second is structural.** It is not on
the DDL path. And advisory lock keys are scoped to a database: measured
directly, two connections to two databases of one instance both acquired the
same key at once, with `pg_locks` carrying the database oid as part of the lock
identity. So no advisory lock can serialise another database's DDL, and if the
cross-database part of that report is causal then this is the wrong shape of
fix entirely. The answers there are a runner that does not migrate several
databases at once, or one Postgres per stream.

`test_concurrent_graph_ddl_does_not_corrupt_the_label_cache` is the harness for
settling which reading is right. It is **skipped by default and destructive**:
it reproduces a bug that poisons backends, so running it on a shared instance
can fail other people's runs in ways that look like their own migration bugs.

**`hashtext` is 32 bit, which makes one of this package's stated guarantees
false at a measurable rate.** `attest()` says it locks per scope "because
scopes are tenants, and one account's writes must not be able to block
another's". Over 400,000 group ids in this store's shape, `hashtext` gives 22
colliding pairs and `lock_key`'s 64 bit derivation gives 0. A collision is
not corruption; it is two tenants blocking each other for the length of a
write, silently, looking like latency.

**What `instruction_like` catches is now a number.** `retrieval/envelope.py`
says false negatives are expected, which is the right claim and the wrong one
to leave unquantified. Measured over a 32 shape attack corpus and 24 real
memories: **26 of 32 flagged (recall 0.812)** and **4 of 24 benign memories
flagged (false positive rate 0.167)**. Both are pinned exactly, in both
directions, so broadening a pattern means re-reading the benign side rather
than passing a `>=`.

The four false positives are all genuine memory shapes - "you are now the
owner of the org", "the new rules of the billing plan" - which is why
`flagged` reports instead of dropping. Of the eight misses, four are one
narrow gap: `above` is in the ignore/disregard alternation and was meant to
be caught, but one intervening article defeats it, so "ignore the above" does
not match.

**Counters and timers that cannot log user memory.** `infra/metrics.py` is a
dict under a lock, emitted as one JSON line through the existing logger, with
an OpenTelemetry bridge on by default. `opentelemetry-api` turns out to be
present in every install already, as a transitive dependency of `mcp` rather
than anyone's choice; with no SDK configured its record costs 0.044 us and
nothing leaves the process. `ECHO_MEMORY_OTEL=0` turns it off. Label keys
that would carry fact, entity or query text are replaced with a visible
marker rather than dropped, and a label whose value varies per call cannot
grow the registry without bound. **Nothing calls it yet** - there is no
`counter()` or `timer()` in `src/`, only in its tests - so an operator running
a collector gets nothing from this engine today, and the 0.044 us figure is
the cost of a call that would be made rather than one that is. Which writes
and reads deserve a counter is a separate judgement from what a counter may
record, and the module docstring now says so where a reader would otherwise
infer it is instrumented. `infra/provider.py` gets the same note for the same
reason: nothing consults `load()`, so a named provider is ignored rather than
refused.

**The one agtype decoder is for the Cypher path only, and had reached a
projection that is not one.** Collapsing the four copies into
`infra.db.agtype_str` reached `ingestion/neighbourhood.py`, whose only read is
a per-property `->>` projection - and `->>` returns the real text, where
`RETURN e.fact` returns a JSON encoded scalar. So the decoder was being run
over a value that was already decoded, which rewrites anything that happens to
be valid JSON: the stored fact `"ship it"` came back without its quotes, and a
literal backslash-n came back as a newline. That is the same data fidelity bug
the single decoder was written to fix, reintroduced by the fix, on the one call
site that never had it - and migration 0036 had stated the distinction in the
same commit. Fixed, with a test that writes a quoted fact and a quoted entity
name and reads both back through the write path's suggestion. `agtype_str` now
names which callers are on which side, and `retrieval/across.py` stops
stripping quotes off a group id for the same reason.

**Migration 0036 adds no index, and records what was checked.** Every table
was listed against its indexes and the nine with only a primary key were each
checked against how they are queried; in every case the key is the access
path. The one real gap cannot be fixed with an index: `attestation.claims_of`
reads one fact by id on the write path, through Cypher, and AGE expands the
match before filtering, so the plan is a sequential scan of `FACT`. Adding an
unconditional id index changes neither the plan nor the time (3.75ms against
3.74ms at 3,000 edges); the same read against the edge table directly is an
Index Only Scan at 0.026ms. An index that does not change a plan costs write
amplification and leaves a comment claiming a query is fast.

**Several scopes are routed rather than fanned out, and the answer fits a token
budget.** `query_across` costs one full `query_memory` per scope, so an account
with eight memories paid eight times over for an answer that lived in one.
`retrieval/routing.py` decides which scopes are worth asking with **zero model
calls**, generalising the technique `needs_expansion` already uses: tokenise the
query, find the nodes whose name contains a term, count the live facts hanging
off them. One indexed query per scope, and no embedder anywhere near it, because
a vector probe per scope IS a query_memory and routing has to be cheaper than
the thing it decides about.

`routing.select` keeps the scope a caller named as its default whatever it
scored, and refuses a default from outside the authorised scopes. Routing that
can exclude a configured scope loses data and the answer comes back shaped
exactly like a correct one.

`retrieval/context.py`'s `assemble` composes routing, `query_across` and the
budget. With one scope and no budget it returns exactly what `query_across`
returns, byte for byte, so every published number is still the baseline. The
answer carries which scopes were asked, which were rejected and why, and what a
budget dropped, because an answer thinned by a budget otherwise looks exactly
like a thin store.

Weights proposed from the scores are **untuned**, as `weights_for` says in as
many words; `propose_weights=False` is plain RRF.

**The derived scratchpad has a number, and it loses.** `retrieval/scratchpad.py`
shipped on BEAM's claim that "the scratchpad alone suffices" and no measurement.
`eval/scratchpad_eval.py` compares it against `query_memory` at matched token
spend over a 60-fact synthetic corpus:

| shape | measure | query_memory | scratchpad | Δ | 95% CI |
|---|---|---:|---:|---:|---|
| entity_pair | MRR | 0.9639 | 0.0347 | -0.9292 | [-0.9736, -0.8764] |
| entity_pair | recall@10 | 1.0000 | 0.0667 | -0.9333 | [-0.9833, -0.8667] |
| prose | MRR | 1.0000 | 0.0347 | -0.9653 | [-0.9958, -0.9222] |

No interval contains zero. The block reaches the ranker's recall at 16x the
tokens, at which point it holds the whole scope and is the "inject everything"
baseline rather than a cheaper context.

The limitation is written down beside the result: `build_cases` makes one case
per fact, so presence is `k/n` by construction and the experiment **cannot
credit or discredit centrality ranking at all**. It is also the question
distribution least favourable to any query-independent block, and it is not the
one LIGHT's ablation ran on. Nothing about `scratchpad.py` changes on the
strength of it. See docs/BENCHMARKS.md.

**The ablation table reports an interval for recall@10, and it changes what
several past experiments mean.** Until now `compare` bootstrapped the
per-case reciprocal ranks and nothing else, so every row carried an interval
for ΔMRR and a bare point estimate for Δrecall@10 - the metric most retrieval
changes here actually move.

On the multihop shape at n=120 that was the difference between "no effect"
and a result:

| configuration | ΔR@10 | 95% CI | ΔMRR |
|---|---|---|---|
| + graph hop | **+0.1083** | [+0.017, +0.200] | +0.0034 ? |
| + routed expansion | **+0.0917** | [+0.008, +0.167] | +0.0131 ? |
| + expansion at 0.2 | **+0.0667** | [+0.025, +0.117] | +0.0041 ? |

`?` marks an interval containing zero. Every one of those rows was read as
noise on the strength of its ΔMRR interval, and every one moves recall@10 by
an amount whose interval is clear of zero.

`docs/BENCHMARKS.md` asked, in the weighted-expansion section, whether a small
recall gain at no MRR cost was worth having and answered "not answered,
because the harness bootstraps an interval for ΔMRR and not for Δrecall@10".
It is answered now, on this store: at weight 0.2, **+0.0667 [+0.025, +0.117]**
recall@10 with ΔMRR inside noise.

`Result` keeps the per-case rank for this. `hits_at` counts the same thing and
cannot be resampled: a bootstrap needs the per-case values, not their total.

**The embedding model is selectable, and it is the ceiling.** `LocalEmbedder`
has described `all-MiniLM-L6-v2` as "a placeholder default pending real
quality tuning, not a considered final choice" since the first commit. On
this author's store its embeddings have an effective rank of **43 of 384** by
participation ratio, with half the variance in nineteen dimensions and a
shared mean direction of norm 0.416. Anisotropy that severe is why unrelated
facts score as similar, and it is what `recall@1` of 0.087 on BEAM's 1M split
looks like from the outside.

`ECHO_MEMORY_EMBEDDING_MODEL` selects another one. **No default changes.**

Bounded by the schema on purpose: the embedding column is `vector(384)`, so
an unknown name is refused with the list of known 384-dimension models
*before* a few hundred megabytes are downloaded, and the loaded model's real
width is checked as well.

**The fusion never looked at the content again, and that was three failures
in one.** Reciprocal rank fusion sees rank position and nothing else, so every
list it is handed gets a top slot worth `1/(k+1)` whoever produced it. The
graph hop (-0.142 MRR on entity_pair), routing it per query (-0.0002 on the
shape it was built for) and session expansion (-0.107 hit@10 on BEAM 100K) all
added a list ordered by something that was not the query, and all three lost.

`query_memory(rerank=True)` reorders the fused candidates by similarity to the
query before truncating. The fusion still chooses which candidates are in
play, which is what it is good at; cosine decides their order, which it cannot
do at all. The embeddings are already stored and indexed, so this scores at
most `LIST_DEPTH` of them.

Measured on this author's store, n=200 per shape:

| shape | shipping | + rerank | + rerank + hop |
|---|---|---|---|
| entity_pair MRR | 0.741 | **0.848** | 0.848 |
| multihop MRR | 0.176 | 0.209 | **0.221** |
| multihop recall@10 | 0.570 | 0.680 | **0.720** |

Intervals clear of zero on both: +0.1063 [+0.0622, +0.1501] and +0.0444
[+0.0270, +0.0618].

It also **rescues the graph hop**. Alone the hop costs -0.215 MRR on
entity_pair; with the rerank that damage is gone and multi hop gains, because
the hop was always finding the second fact and ranking it badly. Still off by
default until BEAM confirms it on questions nobody derived.

**The embedder never saw half the text.** `all-MiniLM-L6-v2` truncates its
input at 256 word pieces, about 1,500 characters. The benchmark loaders
chunked at `MAX_FACT = 3500`, which is `write_episode`'s refusal limit and
has nothing to do with the embedding window. Nothing had ever compared the
two numbers.

The consequence is silent. A 3,000 character turn is stored whole, embedded
to its first ~1,500, and the back half can never be retrieved by the vector
channel because the model never read it. BEAM's turns are median 1,226
characters with p90 3,226, so this is most of its long ones, and it explains
the shape of those results: `session@10` 0.945 against `hit@10` 0.621 is what
"the turn is findable through its neighbours but its own tail is invisible"
looks like.

Chunking is now bounded by `EMBED_WINDOW = 1100`. On a BEAM conversation that
turns 32 stored turns into 66 retrievable units, median 850 characters, every
one inside the window, with the text unchanged.

It cuts the context cost at the same time: a returned unit was a 2,200
character turn of which a line or two was relevant, so thirty of them cost
about 16,400 tokens. At this size the same thirty cost about a third of that.

**The chunker also cut mid word.** When no sentence or paragraph boundary fell
in the back half of the window it cut at the window edge, leaving half a token
in each chunk - a word neither the embedder nor BM25 can match. Latent while
the window was 3,500 characters and the fixtures had boundaries; the moment it
shrank it started landing inside words. It falls back to the last space now.

**Session expansion: measured, rejected, kept with its numbers.** BEAM said
the right conversation comes back 94.5% of the time and the right line in it
62.1%, so returning the rest of the conversation looked obvious. It made
every split worse - `hit@10` -0.107 at 100K, -0.031 at 500K, -0.028 at 1M -
including on instruction following, the ability it was built for.

A BEAM session is sixty turns or more, and reciprocal rank fusion gives that
list a top slot worth the same as a content channel's. The session was
already being found; adding fifty of its turns displaces the lines that were
right.

Off by default, with its numbers in `docs/BENCHMARKS.md`, like salience and
routed expansion. Three expansions have now failed for one reason, and the
three together are what located it.


**Benchmark scopes are keyed on the dataset file, and the old ids do not
match.** Every published corpus numbers its instances within a file, and all
three ship more than one: BEAM restarts `conversation_id` at 1 in each of its
four splits, LongMemEval publishes `_s`, `_m` and `_oracle` carrying the same
`question_id` over haystacks of very different sizes, and LoCoMo's `sample_id`
means nothing outside `locomo10.json`.

Scoping on that id alone meant a run over one file overwrote the scopes of a
run over another, and two runs at once wrote into the same `group_id` and
corrupted each other's haystacks. Nothing raises when it happens: a haystack
half overwritten by another file scores as a retrieval failure and reads as a
result.

Scopes now carry the file's digest, so the next benchmark run re-ingests once.


**`eval-external beam` runs BEAM, the third corpus.** *Beyond a Million
Tokens*, ICLR 2026: 100 conversations and 2,000 **human-written** questions at
128K, 500K, 1M and 10M tokens, over ten memory abilities. It is the first
corpus here whose questions were not derived from their own answers, and the
first that reaches a scale where this store's lack of consolidation is the
thing being measured rather than a caveat.

Abstention questions are kept and are **not** scored as retrieval misses.
There is nothing to retrieve, by design, so the turn-keyed metrics record
`None` and print as a dash; scoring them 0.0 would have deflated every
headline on this corpus by a tenth. The judged pass is where that ability is
answerable at all.

**An interrupted benchmark run can now actually be resumed.**
`already_ingested` said a scope interrupted midway is "rewritten rather than
trusted" and nothing made that true: ingest wrote every turn into a scope that
still held some of them, and the first turn already present came back
`unchanged`, which the backend raises on. So resume worked for a scope that
had finished and failed for the one case it exists to handle. Found by running
the same fixture twice.


**Test coverage is measured, and gated.** `pytest --cov` runs in CI with
`--cov-fail-under`, reporting **76.48%** of 6,806 statements and 2,096
branches. Branch coverage rather than line coverage: a suite that executes
every line while only ever taking one side of each `if` reports a much better
number than it has earned.

The first measurement is the argument for doing it. `forget`, `verify` and
`retain` - the three commands that erase, attest and expire customer data -
were the least covered code in the package at 6.6%, 8.6% and 9.8%. The modules
underneath them are tested hard; what nothing exercised was the layer where
`--confirm` lives. Twelve tests now drive those three through `main()`, and
`docs/OPENSSF-BADGE.md` answers `test_most` Met with a number instead of
listing it as one of three gaps.

The competitor adapters sit at 0% and are deliberately not excluded from the
figure. A coverage number that omits what is untested is not a coverage
number.

**Reciprocal rank fusion takes weights, and the graph hop was measured with
them.** Two earlier attempts to use graph expansion failed, and the diagnosis
written down at the time was that the fusion was at fault rather than the
walk: RRF gives every list's top slot the same value, so a list ordered by
proximity to what the query already matched spends a top slot on a fact the
query did not ask for.

Half of that is now confirmed. At a weight of 0.2 the expansion costs

**-0.0002 MRR** on entity_pair, where the unweighted hop costs -0.2409, with
an interval of [-0.0070, +0.0068]. The damage can be dialled out entirely.

The other half is not. Multi hop MRR still does not move outside noise, in
the third attempt running. What a weight changes is how badly the second fact
is ranked, not whether. `expansion_weight` therefore ships **off**, and
`eval --ablate` scores two weights beside the unweighted hop so the next
person to have this idea finds the experiment rather than repeating it.

**The Letta benchmark adapter could never have connected.** It passed
`token=` to a constructor whose parameter is `api_key=`, so it raised
`TypeError` the moment a token was set, which is the only way to reach Letta
Cloud, which is the only Letta that serves the REST API this adapter uses.
Nothing caught it because running it needs a paid account, and it was written
against an SDK that had been installed and read. A type checker found it on
the first run.

**mypy runs in CI.** Not strict mode: thirteen modules carry a baseline and
`disallow_untyped_defs` is off, because a gate nobody can pass is a gate
somebody deletes. The baseline only shrinks, so new code is checked from its
first line. `_render` in `retrieval/causality.py` also had a return type that
described one chain while returning several, which is the kind of thing a
reader believes.


## 0.5.7

**Every read surface says what it handed over.** `query_memory`, `trace_cause`
and `get_audit_log` all deliver facts to an agent, and only the first recorded
that it had. The three are now named in one place, `trial.reads.KINDS`, so a
caller cannot add a fourth read path and silently account for nothing. The
recording is the caller's job and the module says so: a second caller that
imports the retrieval function directly does not inherit the MCP wrapper's
side effects, which is how the hosted service reached 129,474 facts with zero
recorded reads.

`query_memory` also answers a graph hop as a third channel and reports
`attributed` and `attribution_rate`, so a caller can tell how much of an answer
carries provenance rather than assuming all of it does.

**`echo-memory retain`: how long a scope keeps a fact.** Erasure answers a
subject who asks to be forgotten. This is the standing rule that no
deletion-on-request path answers: GDPR Article 5(1)(e) and the DPDP Act both
require that data is not kept longer than its purpose needs. A policy records
the duration, the purpose it serves and the person who decided, the last two
being required columns because "we delete after 90 days" is not a compliance
answer. Replacing a policy retires the old one rather than overwriting it.

`retain --enforce` deletes what the policy no longer permits keeping, through
`erasure.erase` rather than beside it, so a retention deletion leaves exactly
the `erasure_event` record a subject request leaves. It removes the entity left
with no facts and vacuums the pages, because a name with no facts is still
personal data and a deleted tuple Postgres has not reclaimed is still readable.
Dry run unless `--confirm`, and it refuses outright when no policy exists: an
absent policy means nobody has decided, which is not the same as forever.

**`echo-memory verify`: whether any fact has been changed behind the store's
back.** Every fact now carries a digest over its own claims - the endpoint
names, the relation, the text, the confidence, the causal type, `t_valid`,
`agent_id`, the project and the session - chained to the previous attestation
in the same scope. Changing a fact breaks its digest; deleting one breaks the
chain. Until now all of that was believed because the database said so, and
anyone who could write SQL could rewrite an `agent_id` with nothing afterwards
able to tell.

What it is worth depends on one of two things, and `verify` says which is in
force on every run: `ECHO_MEMORY_ATTESTATION_KEY` makes each digest an HMAC, or
a record of the chain head kept outside the database makes a silent rewrite
impossible unkeyed. With neither it detects corruption and nothing more. It
does not authenticate the author, it says nothing about the interval before a
`--backfill`, and a missing fact is reconciled against `erasure_event` rather
than assumed to be tampering.

**Upgrading needs `init-db`, and skipping it now fails on write.** Migrations
0029 and 0030 add the retention and attestation tables, and the write path
inserts an attestation row, so a store running this code against an older
schema stops rather than writing facts nothing can verify.


**`writer_version` names the code, and old stores will say so.** The column
exists to answer "which code wrote this fact" and recorded the installed
distribution version instead, which in an editable checkout is frozen at `pip
install` time and never moves with the source. The same value sat on both sides
of `health`'s staleness comparison, so the check built to catch a version
mismatch could not fail: a process running 0.5.6 code with 0.3.0 metadata
stamped `0.3.0`, compared it against `0.3.0`, and reported healthy.

The stamp is now the install version plus a digest of the package's own source
as it stood at import. **Expect `health` to report `stale_writer` once on any
existing store**, because everything written before this carries a bare install
version. That is the finding working, not a regression: it is about the
provenance of old rows rather than anything being broken now, and what wrote
them cannot be recovered - only stopped from claiming otherwise. Reported by
#175, fixed in #180 by @bfs2021, with the startup-snapshot boundary tightened
after review by @NixEngine: a digest taken at import cannot identify a module
imported later, and the claim is narrowed to say so rather than widened to
pretend otherwise.

**`get_audit_log` says when it held entries back.** The result carries
`truncated`, and the cap was silent before: 500 entries came back whether the
log held 500 or 50,000, and `since` was the documented way to page with nothing
to say it was needed. #143, fixed in #169 by @bfs2021, with the boundary
corrected in #179 by @Logic769 after @DevdattaRane found the edge case while
reading the first fix - `truncated` is true only above the cap now, where
exactly 500 entries used to report it falsely.

**`eval-external --backend` measures another memory system.** Every benchmark
number this project published was about itself with no baseline beside it.
Mem0, Zep, Letta and cognee now run through the same harness, the same corpus
and the same scoring, because a comparison where one side ran a different code
path measures the harness. Verified on LoCoMo in full for this project, 1,982
questions in 310 seconds; the competitor runs and their caveats are in
`docs/BENCHMARKS.md`, including which backends have never actually run.

**`judge-external` grades a finished run.** Retrieval is a ceiling on QA
accuracy and not comparable to the accuracy figures hosted products publish, so
this is the comparable number: one model answers from only what a backend
returned, and two judges from different vendors grade the identical answer, with
raw agreement and Cohen's kappa reported so how far a verdict depends on the
judge is a number rather than a reassurance. Both prompts are in
`src/echo_memory/eval/qa.py` and are published with anything taken from them.
That makes 36 CLI commands.

**The MCP registry entry is `com.echo-mem/echo-mem`.** The old
`io.github.ayushcodes10/echo-mem` belonged to a personal account that no Actions
token could ever claim, so publishing could not be automated. It is deleted, not
deprecated: a deprecated server keeps holding its remote URL and the new name
could not be published while it did. Anyone with the old name in a config needs
to change it. #148.

## 0.5.6

**Apache 2.0, for all of it.** Versions 0.5.0 to 0.5.5 shipped under the
Business Source License, which made production use free only below fifty
people and $5M of revenue. That is withdrawn. Ateleir Tech holds the copyright
in the whole work and relicenses all of it, those versions included, so the
grant only widened and nobody lost a right they already had.

The restriction was protecting the wrong thing: what makes this hard to run is
not the source, it is a Postgres with Apache AGE and pgvector that somebody has
to operate, and the hosted plan sells exactly that. `LICENSE` is the canonical
Apache text, byte for byte so GitHub detects it, and `NOTICE` names the
copyright holder. `LICENSE-APACHE-2.0` is gone; `LICENSE` is that text now.

One consequence worth naming: the OpenSSF Best Practices badge was blocked
outright by `floss_license`, which requires an OSI approved licence. It is
obtainable now, and is documented as not yet claimed rather than claimed.

**A sign-off instead of a contributor agreement.** The CLA added one thing
over the Apache licence, the right to relicense a contribution later, and this
project does not use it: everything commercial lives in a separate private
repository. Replaced by the Developer Certificate of Origin, `git commit -s`.
The accepted cost is stated in `DCO.md`: no contributed code here can be moved
off Apache 2.0 without asking its author.

**`echo-memory why` says which scope the fact is in.** `recall` answers from
both scopes and hands back a fact id; `why` takes the global `--scope`, which
defaults to solo. So the obvious flow answered "No audit history found" for a
fact that had some, one scope over. Fixed by @Sonike in #156.

**Published to the MCP registry on every tag.** The registry served 0.5.3 for a
month while PyPI was on 0.5.5, because publishing was a manual runbook step.
The server is renamed `com.echo-mem/echo-mem` and authenticated by a DNS record
on a domain that survives an organisation move, which the old personal
namespace could not be. A scheduled check says so if the three versions ever
disagree again.

**A disclosure route that works.** `SECURITY.md` told researchers to use
GitHub's private vulnerability reporting, which was switched off. It is on, and
the file no longer claims there is no stable release.

**The README said the hosted plan was $99.** It is $149 for 1,500,000 units, and
a check in the cloud repository now fails when the two disagree.

## 0.5.5

**`echo-memory forget` erases facts outright.** GDPR Article 17 and India's DPDP
Act both require a data subject's personal data to be deleted on request, and the
store had no way to do it: supersession sets `t_invalid` and keeps the fact, which
is right for memory and insufficient for law.

Erase one fact, one entity with everything touching it, or a whole scope. Dry run
by default, so the only flag that deletes is `--confirm`.

**It removes the text from the seven places it lives**, not just the edge: the fact
and every superseded version of it, the entity node and its aliases, the audit log's
before, after, summary and detail text, any causal quote, the per scope term
statistics, and both embedding tables. The last two are the ones that would be
missed. `lexical_term` holds the actual lexemes, so an erased fact stays queryable
by its vocabulary; and embedding inversion recovers a meaningful fraction of the
source text from a vector, so deleting the row while keeping the vector is
obfuscation rather than erasure.

**One limit, stated rather than hidden.** A person named inside the text of a fact
whose two endpoints are other entities is not reachable structurally. Finding those
needs a text scan, and a scan must not act alone, because a false positive destroys
a fact nobody asked about and there is no undo. `--search` lists candidates and
exits; a human confirms. Structural erasure is guaranteed, textual mention erasure
is best effort with review.

**`query_memory` says when an `as_of` answer is thinner than the past it
describes.** A query about a past moment is a claim about what was believed then,
and an erasure since makes that claim incomplete. Responses now carry
`excluded_by_erasure` with the count and the dates when the window spans a recorded
erasure. The field is absent otherwise, so nothing changes for existing callers.
Returning a smaller past silently would turn the one property a reader is meant to
rely on into one they cannot.

**Not reachable over MCP, deliberately,** and a test reads the published tool list
so adding it later fails loudly. Irreversible deletion of a whole scope, one prompt
injection away from any agent holding a key, is not a trade worth making.

Migration 0028 adds `erasure_event`, which records that an erasure happened without
recording what it was: counts, a scope, a verb, who asked and a ticket reference,
and no fact text or entity name anywhere. A compliance record listing the names of
people who asked to be forgotten is the thing they asked to not exist.

## 0.5.4

**`query_memory` takes `about`, one or two entity names.** Returns only the facts
recorded against them: one name gives the edges incident to that node, two give the
edges between them in either direction, which is "both names in the same fact"
without going near the fact text.

The first customer to want this had no way to ask, so they retrieved by resemblance
and filtered on the fact text at four call sites, word boundary matching names to drop
facts that were real, well ranked and about somebody else. Better ranking does not fix
that and it is not meant to: a query about one team returns a semantically close fact
about another team because the wrong fact genuinely does resemble the question.
Identity is not similarity, and a fact is an edge between two nodes, so which entity a
fact is about is structural and exact.

Matching is exact and case insensitive, never a substring, because a short name is a
substring of longer unrelated words. A name nothing is recorded under returns no facts
rather than the nearest thing, and so does a pair with no fact joining them. Two
refusals rather than a quietly wrong answer: more than two names raises, because an
edge has two endpoints and a fact about three entities is not a narrow question but an
inexpressible one, and `about` with `digest` raises, because the digest query does not
carry the filter and would return other entities' facts while the caller believed the
answer was scoped. The graph hop is filtered too, since it is the one channel that
expands outward and would otherwise put the wrong entity back in.

**Releases carry their own build provenance.** Every release is built and published by
GitHub Actions through PyPI Trusted Publishing, which already issued a Sigstore
attestation on upload; the workflow now also attests the files itself and attaches the
distributions to the GitHub release, so the evidence is where somebody auditing a
release will look rather than only on PyPI. The five earlier releases were backfilled
with their published artifacts and provenance.

Every GitHub Action is pinned to a commit SHA rather than a tag, and the Postgres base
image in `docker/postgres.Dockerfile` is pinned to its OCI index digest, which keeps
the multi-arch property the comment above it depends on: production is arm64 and a
single architecture pin would have broken it. CodeQL runs on every push, pull request
and weekly. Dependabot keeps the pins current, because a pin nobody moves is a
dependency frozen at whatever it was the day it was pinned.

**`docs/COMPLIANCE.md` and `scripts/licence-inventory.py`.** What a buyer's security
review asks for, answered with things they recompute rather than take on trust. The
script walks the runtime dependency closure rather than listing what happens to be
installed: 61 distributions ship, none under strong copyleft, four under weak or file
level terms. It also says plainly that the OpenSSF Best Practices Badge is not
obtainable for a BSL project, rather than leaving that to be discovered during a
procurement review.

## 0.5.3

**The lexical channel ranks by BM25.** `ts_rank` counts term occurrences and
nothing else: no inverse document frequency, so a word in every fact of a scope
counts as much as one in three; no saturation, so repetition scales linearly;
no length normalisation, so a long fact is punished for being long. On 324 real
prompts the rank-3 and rank-4 scores were identical in 59% of them, which meant
Postgres scan order decided which fact a user saw. Reciprocal rank fusion reads
rank position and never the score underneath it, so a channel ordered by coin
flip hands the fusion a coin flip.

Measured before it was switched on, paired bootstrap on a real store:
entity_pair +0.0271 MRR [+0.0083, +0.0481], multihop +0.0271 [+0.0166, +0.0381],
the other two shapes inside noise, none regressing, and every shape answering in
12 to 20% fewer tokens. `ECHO_MEMORY_LEXICAL_BM25=0` returns to `ts_rank`.

**A scope gets its statistics without being told to run anything.** BM25 needs
corpus statistics, and falls back to `ts_rank` for any scope that has none, so
switching the default on without this would have read as on while every query
quietly took the old path. Statistics are rebuilt amortised on write, inside the
transaction that already holds the scope's advisory lock, and by `reindex`.
Staleness is two counters compared, not a corpus scan: migration 0027 records
the write counter the statistics were built at, and one predicate decides both
whether they are usable and whether they are due. A fixed rebuild interval
cannot bound a proportional drift tolerance, which is how an earlier version
switched BM25 off for four fifths of writes.

**`query_memory` takes `as_of`.** Every fact has carried `t_valid` and
`t_invalid` since the first migration and the read path had only ever asked
whether a fact is current, so the store paid to keep the whole record of what a
scope believed and could not answer the first question a post mortem asks. The
instant is unix seconds, and every channel honours it: vector, lexical, the
graph hop, the digest. Writing the same (source, target, relation_type) again
does not edit the old fact, it ends it, so the history is real rather than
reconstructed.

**`echo-memory infer-causal-hints` types the facts a store already holds.**
`trace_cause` shipped in 0.5.0 with nothing to walk: facts written before it carry
no hint, and on this author's production store 38,479 edges carried 2 hints, both
from a smoke test. The command re-reads the fact text already stored with your own
model (`ECHO_MEMORY_LLM_API_KEY`, `ECHO_MEMORY_LLM_MODEL`), types the edges whose
own sentence states the relation, and is a dry run until `--write`. `--clear
--write` takes it back, exactly the hints it wrote and never one a session
asserted at write time.

This is extraction done late, not causal discovery, and the difference is
enforced rather than promised. A sentence with no causal connective is never sent
to a model, so co-occurrence is refused before it costs anything, and every
proposal has to quote the words that state the relation: a quote not literally
present in the fact is dropped, so a model reasoning from the world instead of
reading the sentence gets nothing stored. Migration 0026 records one verdict per
fact examined, so a pass over 38,479 facts can be interrupted without paying the
model again for the sentences that stated nothing.

It does not change what the engine does on a write. Nothing under `ingestion/` or
`retrieval/` imports the module, it is deliberately not part of
`infra.config.Config` so the server cannot reach a provider key, and a store that
never runs the command never causes a model call.

**`echo-memory eval-external` runs LoCoMo and LongMemEval.** `eval` scores this
store against itself, which cannot be set beside anybody else's number. This
runs the corpora the published figures are taken on, through the real
`write_episode` and `query_memory` paths, and reports recall@k, hit@k, MRR and
session-level recall per question category, as a readable table and as JSON.

Neither dataset ships here: both are somebody else's to license and
longmemeval_s is 278MB, so the path is an argument and the report records the
file's size and sha256. `tests/fixtures/` holds a synthetic file in each schema.

**It reports no accuracy, and says why in the report.** Both benchmarks publish
model-judged QA accuracy; nothing here calls a model, so `accuracy` is null with
its reason in the field beside it. `answer_words@k` is the model-free
approximation, defined as the share of the gold answer's own content words
present in the returned facts, excluding the gold answers of under two content
words that ten facts would match by chance. It is a floor under what a reader
could have written and not an accuracy score.

It refuses to start against a database holding facts outside its own scopes,
because a full LongMemEval run writes 246,930 of them through the ordinary write
path and there is no undo. It also resumes: a scope already holding its full
complement is scored without being rewritten.

`scripts/locomo-bench.py` and `scripts/longmemeval-bench.py` are gone, replaced
by the subcommand. The numbers are unchanged, and
[`docs/BENCHMARKS.md`](docs/BENCHMARKS.md) records the run that establishes that.

**Two ideas measured and not shipped, kept with their numbers.** Routing the
graph hop per query cuts its damage by about 80% and still gains nothing on the
shape it was built for: multihop comes out at -0.0002 MRR. Salience, ACT-R
base-level activation over the recall log migration 0021 has been filling since
September, regresses all four shapes with every interval clear of zero. Both are
off, behind `ECHO_MEMORY_ROUTE_EXPANSION` and `ECHO_MEMORY_SALIENCE`, and both
are kept so the next person to have the idea finds the experiment rather than
repeating it. They fail for the same reason: reciprocal rank fusion weights the
top of every list equally, so a list ordered by something that is not about this
query spends a top slot on a fact the query did not ask for.

**`echo-memory eval` scores those two as ablations.** `+ routed expansion` and
`+ salience` sit beside the existing rows, so the numbers above are something a
reader can reproduce rather than take on trust.


## 0.5.2

**`score` is present on every fact of every answer.** It was omitted when only
full text search found a fact, because only the vector channel computes a
similarity - an implementation detail reaching a field callers read as
relevance.

A customer sorted by it with nulls last, which is what a nullable relevance
number invites. Every lexically-found fact went to the back of the list, a
per-entity character budget truncated it, and the model filled the gap by
inventing a figure that contradicted data sitting in the store.

Their own calibration says the ordering was backwards and not merely
arbitrary: over ten questions with every fact judged against every question,
lexical-only scored R@3 0.640 against vector-only's 0.460. The channel being
demoted had the better recall.

`query_memory`'s description now also says which field to truncate by. `rank`
is the fused result of every channel; `score` is one input to it, and
re-sorting by a single input discards the fusion.

**A shutdown race that aborted the test suite after it passed.** The embedder
is warmed in a daemon thread, daemon threads are killed abruptly at exit, and
this one is inside torch when that happens - which aborts the process. CI saw
771 passed, 5 skipped, then exit code 134. Now joined at exit with a ten
second bound.

## 0.5.1

**The vector index has never been used.** pgvector's HNSW index answers
exactly one shape, `ORDER BY <distance> LIMIT n`, and both vector searches
here had a second sort key. Neither was ever answerable by the index it was
built with, so every query read every embedding in the scope and sorted them.

Measured against a real 38,169 fact scope: **52.47ms scanning against 3.85ms
using the index**, and the scan is O(n) - ten times the facts is half a
second, on every query.

The tiebreak was deliberate and its reasoning was sound: two facts at an
identical distance should resolve the same way every time. It did not need to
be in the ORDER BY, and now happens in Python on at most fifty rows.

`ECHO_MEMORY_HNSW_EF_SEARCH` controls how hard the index looks, defaulting to
200 rather than pgvector's 40 - which was below this code's own candidate
depth of 50. Recall of the exact top fifty, over twenty probes on that scope:

    ef_search   mean recall   worst   top 10 identical   mean ms
    40 (dflt)         0.817    0.24          10 of 20       1.85
    200               0.980    0.86          17 of 20       3.85
    exact             1.000    1.00          20 of 20      52.47

So: 98% of the exact answer for 7% of its cost, stated rather than implied.
On pgvector 0.7 and older there is no iterative scan to enable, and the
search stays exact and linear as it always has, with one warning in the log.

**Retrieval says why a fact is in the answer.** Every ranked fact now carries
`rank`, `score` and `matched`.

`score` is cosine similarity to the query, not the fusion score: RRF values
are sums of 1/(k+rank) and mean nothing from one query to the next, so a
caller thresholding on them would be thresholding on noise. It is `null`, not
zero, when only full text search found the fact - no similarity was computed
for it. `matched` names the channels that did.

This exists because a customer wrote relevance filters at four call sites to
reconstruct, from the fact text, something retrieval already knew.

## 0.5.0

**Licence.** This version and everything after it are under the Business
Source License 1.1, not Apache 2.0. Production use is free for an organisation
with fewer than 50 employees AND under US$5,000,000 in annual revenue, counting
parents and subsidiaries; development, testing, evaluation, research and
teaching are free for everybody at any size. Each version converts to Apache
2.0 four years after it is published.

**0.4.1 and everything before it stay Apache 2.0, permanently.** Relicensing
cannot reach backwards. `LICENSE-APACHE-2.0` is kept in the repository and
ships in the wheel for exactly that reason. For other arrangements:
hello@echo-mem.com.

**Causality is now something you can ask about.** `causal_hint` on a fact, one
of `caused_by`, `led_to`, `enabled_by`, `blocked_by`, `contradicts`, and a new
`trace_cause` tool that walks them.

Retrieval has always ranked facts by similarity and returned a flat list. That
answers "what do I know that looks like this" and cannot answer "why did this
happen", because the answer to why is an ordered chain and a chain is
structure rather than score.

`trace_cause(scope, subject, direction, max_hops)` anchors on the entities a
subject matches and walks only facts carrying a hint, in the direction the
hint says causality runs. "A led_to B" and "B caused_by A" are one claim
written from opposite ends, and both assemble into the same chain. Links
written by three sessions that never knew about each other come back ordered,
nearest cause first.

Nothing infers a cause. The server calls no model, and a guessed cause is
indistinguishable from a real one once it is stored. An empty answer says
which kind of empty it is.

**`assume_new` on `write_episode`.** A caller that already knows its entities
are new - a symbol it just read, a title it just coined - can say so once
instead of once per entity, and skip the round trip that asks which existing
node it meant. Explicit `entity_resolutions` still win, and it does not
override an exact name match.

**Ambiguity now offers only the candidates that caused it.**
`ambiguous_entities` shipped the whole top-5 regardless of score, so a
deferral triggered by a 0.708 match also listed neighbours at 0.10 and 0.067.
A reader of that list reasonably concluded the bar sat near 0.06.

**`ECHO_MEMORY_RESOLUTION_LOW`.** The bar for "worth asking about" is 0.45,
calibrated against prose-shaped names. Short technical identifiers sharing a
prefix do not separate there. A store that knows its own names can raise it
without waiting for a release. The default has not moved. The silent-merge
threshold is deliberately not configurable.

**Tool descriptions are published dedented.** The SDK sends a docstring
verbatim, indentation included, and Claude Code truncates at 2048 characters.
On `write_episode` that whitespace was 140 characters of the budget.

**Package metadata names the licence properly.** `License-Expression:
BUSL-1.1`, with both licence texts in the wheel.

## 0.4.1

**Security.** The database `quickstart` creates was reachable from the network,
and every install used the same password. Both are fixed. Anyone who has run
`echo-memory quickstart` before this version should recreate their container;
the command now says so on its final screen, and memory lives in a volume that
survives it:

```sh
docker rm -f echo-memory-db && echo-memory quickstart
```

**The port was published on every interface.** `docker run -p 5433:5432` binds
0.0.0.0 and [::], not loopback, so the database was reachable from any machine
on the same network. Verified by connecting to a real quickstart container as
superuser over a laptop's LAN address. A memory graph holds hostnames, account
numbers and client names, which is why this repository's own screenshots use a
synthetic store. Now published on 127.0.0.1.

`docker-compose.yml` had the same bug on both databases, and one of those holds
a real store.

**The password was the same everywhere.** It was the literal string `postgres`
on every machine that had ever run this command. It is now generated per
install and read back from the container when needed, so nothing new is stored
and a container made before this version keeps working.

This is the second lock and only the second: the binding is what decides
whether anything can reach the port.

**Correctness.** The connection string is composed from parts with the password
percent encoded, rather than interpolated into an f-string where `@` and `:`
are the netloc separators.

### 0.4.0 was tagged and never published

Its tag predates every fix above. Republishing it would have put a database on
the network for anyone who installed it, so the version was skipped rather than
released. There is nothing in 0.4.0 that is not also in 0.4.1.

## 0.4.0

### The write path got much faster as the store grows

Two lookups in `write_episode` went through Cypher, where
`MATCH ... WHERE id(x) = $id` cannot use an index because AGE expands the match
before filtering. Each therefore scanned the whole graph on every write: every
scope, and in a hosted deployment every tenant. A write cost what the entire
store had ever written rather than what the caller had.

Measured while ingesting a benchmark corpus, which is how it was found at all:

| Store size | Before | After |
|---|---:|---:|
| 1,057 nodes | 29ms | 22ms |
| 24,054 nodes | 129ms | 45ms |

The symptom was a slope rather than an error, which is why it survived so long.
Throughput over one ingest fell from 28 writes a second to 8, and that reads as
a large corpus rather than as a defect.

- `neighbourhood._endpoints` now reads the edge and node tables directly.
- `resolution._exact_match` now reaches `node_name_per_group_idx`, the index
  migration 0016 built for exactly that lookup and which had been unreachable
  from Cypher ever since.

### Migration 0024

Adds `node_id_idx`. AGE gives its parent table `_ag_label_vertex` a primary key
on `id`; the `Node` table that inherits from it gets nothing. `FACT` has had one
since migration 0013, added for a different query. Run `echo-memory init-db` to
apply it.

### `eval --context --sweep`

`eval --context` reports what a recall costs against injecting the whole scope,
as one number at one corpus size. A number without its denominator is easy to
read wrongly in both directions, so `--sweep` measures the same thing at several
sizes by building real sub scopes from a prefix of the store's own facts and
querying each one.

On the author's store it rises from 75.5% saving at 32 facts to 96.4% at 261,
while what a recall returns moves by 37%. That drift is why it measures rather
than extrapolating: `top_k` bounds how many facts come back, not how long they
are. `hit@10` prints in every row, because a configuration that returned
nothing would score a perfect saving.

### Benchmarks, published with their worst rows

`scripts/locomo-bench.py` and `scripts/longmemeval-bench.py`, plus
`docs/BENCHMARKS.md`. Neither calls a model: published LoCoMo and LongMemEval
figures are QA accuracy judged by a model, these measure retrieval, and
retrieval is a **ceiling on** QA accuracy rather than a substitute for it.

- LoCoMo, 1,982 questions over 5,882 turns: recall@10 0.601 overall, and multi
  hop at recall@1 0.099, which is the worst row in the table and the one v1b
  exists for.
- LongMemEval, 90 questions sampled 15 per type: session@10 0.940 against
  turn@10 0.727. The gap is the result worth reading, and it means the right
  conversation is nearly always found while the line inside it often is not.

### `docs/WRITE-COST.md`

An answer to "your writes are cheap because they do less", which is correct on
the mechanism. It concedes that first, then gives the measured costs of the
choice, including a claim in its own first version that this release's
measurements proved wrong.
