# Benchmarks

Every number here was taken on a stated date with the command that reproduces
it. Where a number is unflattering it is still here, because a benchmark you
only publish when it wins is marketing.

## What is measured, and what is not

LoCoMo and LongMemEval are published as **QA accuracy**: a model reads what
memory returned, writes an answer, and a second model judges it against a gold
answer. Those are the numbers people quote, including the state of the art
claims made by hosted memory products.

Echo Memory's harness measures **retrieval**: whether the turn holding the
answer came back at all. No model is called anywhere in it, and the machine
readable report it writes says so in the field where accuracy would go.

Retrieval is a **ceiling on** QA accuracy, not a substitute for it. A system
that never surfaces the evidence cannot answer the question, so a low retrieval
number is decisive and a high one is necessary rather than sufficient. These
results are not comparable to a published QA accuracy figure and should never
be quoted as though they were.

There is a second, sharper caveat specific to this design. The harness feeds
**raw, unfiltered dialogue turns**, one fact per turn. That deliberately skips
the step Echo Memory pushes to the calling agent, which is deciding what in a
conversation was worth remembering at all. So these numbers describe the store
with its extraction step removed, which is this architecture's worst case. See
[WRITE-COST.md](WRITE-COST.md) for why that step lives where it does.

## LoCoMo, 2026-09-17

Ten conversations, 5,882 dialogue turns, 1,982 questions whose gold answers
cite the exact turns supporting them.

```bash
curl -sLO https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json
ECHO_MEMORY_DATABASE_URL=postgresql://.../locomo_bench \
    echo-memory eval-external locomo locomo10.json
```

| Category | n | recall@1 | recall@10 | recall@30 | hit@10 | MRR |
|---|---:|---:|---:|---:|---:|---:|
| **overall** | **1,982** | **0.324** | **0.601** | **0.708** | **0.658** | **0.460** |
| temporal | 321 | 0.439 | 0.691 | 0.794 | 0.717 | 0.556 |
| single hop | 841 | 0.383 | 0.680 | 0.773 | 0.697 | 0.498 |
| adversarial | 446 | 0.308 | 0.584 | 0.697 | 0.594 | 0.401 |
| multi hop | 282 | 0.099 | 0.386 | 0.530 | 0.649 | 0.391 |
| open domain | 92 | 0.139 | 0.310 | 0.415 | 0.435 | 0.263 |

`recall@k` is the share of a question's cited turns returned in the top k.

**Multi hop is the worst row and it is the expected one.** recall@1 of 0.099
says that when an answer needs two turns joined, ranking the single best fact
is nearly useless. This is the case v1b's multi hop retrieval exists for, and
the number to beat now exists before the feature does, which is the same
posture as the 187 question MRR 0.212 figure in the README.

**Open domain is low and mostly should be.** Those questions need world
knowledge that is not in the transcript, so no retrieval over the transcript
can supply it. It is reported rather than excluded because excluding a category
because it is hard is how benchmark tables become useless.

**Temporal being the strongest row is a consequence of a design decision, not a
surprise.** Each fact records the date the turn was spoken, in the fact text, so
"when did she say that" has something to match against.

## LongMemEval S, 2026-09-18, stratified sample of 90

500 questions, each with its own haystack of roughly 50 chat sessions, 246,930
turns in total. What was run is **15 questions of each of the six types, 90 in
all, 33,261 turns**, and that is what these numbers describe.

```bash
curl -sLo longmemeval_s.json \
  https://huggingface.co/datasets/xiaowu0162/longmemeval/resolve/main/longmemeval_s
ECHO_MEMORY_DATABASE_URL=postgresql://.../lme_bench \
    echo-memory eval-external longmemeval longmemeval_s.json --per-type 15
```

Not a prefix, and the distinction is not pedantry. The file is ordered by
question type: the first 70 instances are all single-session-user, which is one
of the easiest categories. A `--limit 70` run would have reported turn@10 near
0.95 and been a sample of one category rather than of the benchmark.

Two recalls, because the benchmark supports both and they answer different
questions. `session@k` asks whether the right conversation surfaced, which is
what a reader would then have to read. `turn@k` asks whether the specific line
flagged `has_answer` surfaced, which is what retrieval working should mean for
a store that returns facts rather than documents.

| Question type | n | session@5 | session@10 | turn@10 | turn@30 |
|---|---:|---:|---:|---:|---:|
| **overall** | **90** | **0.882** | **0.940** | **0.727** | **0.834** |
| single session assistant | 15 | 1.000 | 1.000 | 1.000 | 1.000 |
| single session user | 15 | 0.933 | 1.000 | 0.933 | 0.933 |
| knowledge update | 15 | 0.867 | 1.000 | 0.911 | 0.978 |
| temporal reasoning | 15 | 0.839 | 0.933 | 0.756 | 0.924 |
| single session preference | 15 | 0.933 | 0.933 | 0.467 | 0.578 |
| multi session | 15 | 0.722 | 0.772 | 0.297 | 0.590 |

**Fifteen per cell is few, so here are the intervals rather than only the
means.** Overall, 95% confidence: session@10 [0.905, 0.975], turn@10 [0.645,
0.809]. Per type the intervals are wide enough that the middle of the table
should not be ranked: single session preference is 0.467 plus or minus 0.245.
Only the two ends survive that, and they are the interesting parts anyway.

**Multi session is the floor, at turn@10 0.297 plus or minus 0.150.** When an
answer is spread across conversations, ranking the individual lines that carry
it is where this fails, exactly as LoCoMo's multi hop row says. The same
feature, v1b's multi hop retrieval, is the answer to both, and both numbers now
exist before it does.

**Session recall stays high while turn recall falls**, 0.940 against 0.727. The
right conversation is usually found; the specific line inside it often is not.
For a store that returns facts rather than documents that gap is the honest
statement of what is still missing, and it is invisible if only one of the two
is reported.

**Single session preference is the surprise**, session@10 0.933 but turn@10
0.467: the conversation is found almost always and the line inside it less than
half the time. A stated preference tends to be a short aside inside a long
exchange about something else, which is the shape hybrid retrieval handles
worst. Not chased down, and recorded here so it is not quietly forgotten.

## Both of them through `eval-external`, 2026-09-26

The two standalone scripts are now one module behind `echo-memory eval-external`.
The first thing to establish about a rewritten harness is that it did not move
the numbers, so both benchmarks were run again on the same scratch databases the
runs above filled.

LoCoMo, all 1,982 questions, 5,882 facts already present so nothing was
rewritten, 53 seconds:

| Category | n | recall@1 | recall@10 | recall@30 | hit@10 | session@10 | MRR |
|---|---:|---:|---:|---:|---:|---:|---:|
| **overall** | **1,982** | **0.324** | **0.601** | **0.708** | **0.658** | **0.850** | **0.460** |
| temporal | 321 | 0.439 | 0.691 | 0.794 | 0.717 | 0.860 | 0.556 |
| single hop | 841 | 0.383 | 0.680 | 0.773 | 0.697 | 0.925 | 0.498 |
| adversarial | 446 | 0.308 | 0.584 | 0.697 | 0.594 | 0.915 | 0.401 |
| multi hop | 282 | 0.099 | 0.386 | 0.530 | 0.649 | 0.616 | 0.391 |
| open domain | 92 | 0.139 | 0.310 | 0.415 | 0.435 | 0.538 | 0.263 |

Every column the script printed is unchanged to three decimals. `session@10` is
new, and LoCoMo supports it because a `dia_id` names the session it belongs to:
0.850 against turn recall of 0.601 is the same gap LongMemEval showed, on a
second corpus. The right conversation comes back far more often than the right
line in it.

**A resumed run scores facts the old code wrote, so ingest was checked on its
own.** conv-26 written into an empty database wrote 419 facts, the same count
the 2026-09-17 run left in its scope, in 20 seconds, and scored its 197
questions identically: recall@1 0.302, recall@10 0.567, recall@30 0.663, hit@10
0.614, session@10 0.848, MRR 0.415, the same six figures from both databases.

LongMemEval S, the same stratified 15 of each of the six types, 90 questions,
170 seconds:

| Question type | n | recall@1 | recall@10 | recall@30 | hit@10 | session@10 | MRR |
|---|---:|---:|---:|---:|---:|---:|---:|
| **overall** | **90** | **0.181** | **0.727** | **0.834** | **0.833** | **0.937** | **0.428** |
| single session assistant | 15 | 0.467 | 1.000 | 1.000 | 1.000 | 1.000 | 0.617 |
| single session user | 15 | 0.300 | 0.933 | 0.933 | 0.933 | 1.000 | 0.501 |
| knowledge update | 15 | 0.100 | 0.911 | 0.978 | 1.000 | 1.000 | 0.504 |
| temporal reasoning | 15 | 0.156 | 0.756 | 0.924 | 0.867 | 0.933 | 0.515 |
| single session preference | 15 | 0.000 | 0.467 | 0.578 | 0.533 | 0.933 | 0.119 |
| multi session | 15 | 0.067 | 0.297 | 0.590 | 0.667 | 0.756 | 0.310 |

`recall@k` here is what the 2026-09-18 table called `turn@k`, and it is identical
in every cell. **One cell moved**: multi session `session@10`, 0.772 to 0.756.
Two things changed between the runs and neither can be ruled out from here. 89 of
the 90 scopes were already present and one was not, so 527 turns were written
fresh into that scope. And 0.5.1 made vector search use the HNSW index, which is
approximate: 98% of the exact top fifty rather than all of it. That every other
cell of both tables is identical to three decimals is the useful thing this run
says about that change, and it is a stronger statement than the 0.980 recall
figure on its own.

recall@1 and MRR are printed for LongMemEval for the first time, and
`single-session-preference` at recall@1 0.000 and MRR 0.119 is the sharpest
statement of the gap in the table above: the conversation is found 93% of the
time and the line inside it is never ranked first.

### The closest this gets to accuracy without a model

`answer_words@10` is **0.629** on LoCoMo, over the 1,242 of 1,982 questions whose
gold answer has two or more content words, and **0.775** on the LongMemEval
sample, over 62 of 90.

It is the share of the gold answer's own content words that appear in the ten
facts that came back. It is not accuracy and must not be quoted as though it
were: it undercounts every answer that paraphrases the transcript, which in
LoCoMo is most of them, so it is a floor under what a reader could have written.
The excluded questions either supply no gold answer at all, which is true of
LoCoMo's 446 adversarial ones, or supply one that ten facts would match by
chance, which is what "yes" and "2022" would do to this metric.

The `accuracy` field in the JSON report is `null`, with the reason beside it, for
as long as no model is called anywhere in this harness.

### Getting the two files

```bash
curl -sLO https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json
curl -sLo longmemeval_s.json \
  https://huggingface.co/datasets/xiaowu0162/longmemeval/resolve/main/longmemeval_s
```

Neither needs a credential or an account as of 2026-09-26. What was measured
above, and what the JSON report records for every run, is:

| File | Bytes | sha256 |
|---|---:|---|
| locomo10.json | 2,805,274 | `79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4` |
| longmemeval_s | 278,025,796 | `08d8dad4be43ee2049a22ff5674eb86725d0ce5ff434cde2627e5e8e7e117894` |

The LongMemEval hash is also what the Hub serves as that file's `x-linked-etag`,
which is what makes it a revision identifier rather than only a checksum.

A full LongMemEval run is 500 scopes and 246,930 facts, which is hours and not
something to start on a machine you need. `--per-type N` is the honest subset and
`--limit N` is a smoke test, for the reason in the section above.

## Context cost as the store grows

`eval --context` reports one number, and a number without its denominator is
easy to read wrongly in both directions. `eval --context --sweep` measures the
same thing at several corpus sizes, by building real sub scopes from a prefix
of the store's own facts and querying each one.

On this author's store, 2026-09-17:

```
    facts    inject   recall   hit@10   saving
  --------------------------------------------
       32     4,531    1,108    0.900    75.5%
       65     9,371    1,168    0.887    87.5%
      130    21,288    1,431    0.911    93.3%
      261    42,633    1,522    0.946    96.4%
```

Across 8x of corpus growth the cost of injecting everything rose 9x, while what
a recall returned moved **+37%**. The recall cost is bounded, not fixed, and the
sweep prints the drift rather than assuming it away: `top_k` limits how many
facts come back but not how long they are.

`hit@10` is printed in every row deliberately. A saving is only worth having if
the answer is still in what came back, and a configuration that returned nothing
would score a perfect 100%.

## What a write costs as the store grows

Found while ingesting LongMemEval, by noticing that throughput fell from 28
writes a second to 8 over one run and then checking whether that was the
machine or the store. It was the store: an empty database on the same machine
at the same moment still ran at 28/s.

| Store size | Before | After |
|---|---:|---:|
| 1,057 nodes | 29ms | 22ms |
| 24,054 nodes | 129ms | 45ms |

Two defects, both the same shape. A neighbourhood lookup and an entity lookup
each went through Cypher, where `MATCH ... WHERE id(x) = $id` cannot use an
index, because AGE expands the match and filters afterwards. Each therefore
scanned the whole graph on every write: every scope, and in a hosted deployment
every tenant. Read off the tables directly they are index lookups, and one of
them reaches an index that migration 0016 had already built for it.

The remaining growth, roughly 2x across that range, is the vector index getting
larger as it gains rows. That one is real rather than a defect, and it is the
number to beat next.

## The graph hop, measured after it stopped costing a minute

`query_memory(graph_hops=1)` expands from the facts a query already found, and
has been off by default since it was written. It turned out to take **58,356ms
against 44ms** on a 376 fact scope, because its Cypher left the pattern unbound
and AGE walked every edge in the database per seed. That is now 21.1ms against
21.4ms: the hop is free.

Which made a full ablation worth running, on this author's store, 2026-09-22:

| shape | shipping | + graph hop | ΔMRR | 95% CI |
|---|---:|---:|---:|---|
| entity_pair | 0.641 | 0.499 | −0.142 | [−0.182, −0.104] |
| entity_single | 0.690 | 0.591 | −0.099 | [−0.135, −0.062] |
| prose | 0.974 | 0.849 | −0.125 | [−0.158, −0.094] |
| multihop | 0.196 | 0.200 | +0.003 | [−0.022, +0.028] |

**It stays off.** Three intervals clear of zero in the same direction is not
noise: on a question one fact answers, the neighbours of that fact dilute the
ranking.

The thing it does buy does not show up in MRR at all. On the multihop shape,
recall@10 rises **0.635 to 0.769**. It finds the second fact and ranks it
badly, which is why the code is kept, and why the useful version of this
feature turns the hop on per question rather than for everybody. Nothing can
yet tell a multi hop question from a single hop one, and that is the actual v1b
problem.

## Against Mem0, Zep, Letta and cognee, 2026-10-27

Every number above is about this system with nothing beside it, which is the
limitation issue #147 names. `eval-external --backend` runs another memory
system through the same harness: the same corpus, the same scoring, the same
code path, because a comparison where our side ran one path and theirs ran
another is measuring the harness.

### The baseline this comparison uses

LoCoMo in full, all ten conversations, 5,882 turns into an empty scratch
database in **310 seconds** (18.9 turns/s), 1,982 questions scored. Dataset
sha256 `79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4`.

<!-- locomo-baseline: the run the README quotes. tests/unit/test_benchmark_claims.py
     reads the overall row below and fails when the README stops agreeing with it.
     Moving this comment to a later run is how the README's figures are updated;
     editing the README alone will not pass. -->

| Category | n | recall@1 | recall@10 | recall@30 | hit@10 | session@10 | MRR |
|---|---:|---:|---:|---:|---:|---:|---:|
| **overall** | **1,982** | **0.341** | **0.643** | **0.725** | **0.700** | **0.907** | **0.485** |
| temporal | 321 | 0.450 | 0.692 | 0.775 | 0.720 | 0.900 | 0.565 |
| single hop | 841 | 0.385 | 0.712 | 0.784 | 0.729 | 0.976 | 0.514 |
| adversarial | 446 | 0.380 | 0.722 | 0.794 | 0.729 | 0.980 | 0.497 |
| multi hop | 282 | 0.088 | 0.361 | 0.503 | 0.631 | 0.681 | 0.360 |
| open domain | 92 | 0.136 | 0.319 | 0.362 | 0.435 | 0.647 | 0.260 |

`answer_words@10` 0.629 over the 1,242 questions with two or more content
words in their gold answer.

**These numbers do not measure the graph.** The ingest writes one fact per
turn as `speaker --said--> utterance`, which leaves a star rather than a
graph, so the hop and the path channel have nothing to walk. See
[What the LoCoMo ingest leaves behind](#what-the-locomo-ingest-leaves-behind-2026-12-12).

**This is not the same as the 2026-09-26 row above.** MRR 0.460 to 0.485,
recall@10 0.601 to 0.643, on the identical corpus, the identical question set
and the same scoring code.

The delta is **not attributed to any one change here, because it has not been
ablated.** Several retrieval changes landed in between, and the most likely
contributor is BM25 replacing `ts_rank` on the lexical channel: that went in at
15:24 on 2026-09-26 and the run above it was recorded at 14:37 the same day, so
it is genuinely after it rather than merely later in the file. Saying which
change earned the 0.025 would need each one run on its own, which is what
`eval` and its ablation flags are for and is not what this section measured.

Both rows are kept rather than the older one being overwritten. A benchmark
file that only ever shows the current number cannot be used to check whether a
change helped.

Multi hop at MRR 0.360 and open domain at 0.260 remain the weak shapes, and
`session@10` 0.907 against `recall@10` 0.643 is the same gap both corpora have
always shown. The right conversation comes back far more often than the right
line in it.

### Full recall, 2026-12-12

`recall@k` gives partial credit per cited turn: two of a question's three is
0.667. A question that cites several turns needs all of them, so
`full_recall@k`, printed as `FR@k`, is the share of questions with **every**
cited turn inside the top k. Multi hop is where the two part company, because
the harness loader counts 3.13 cited turns per multi hop question on average
against 1.07 for single hop.

LoCoMo in full again on 2026-12-12: 5,882 turns into an empty scratch database
in 323 seconds, 1,982 questions, the same dataset sha256 as the table above.

<!-- locomo-full-recall: tests/unit/test_benchmark_claims.py reads the table below
     and checks it against itself and against the baseline's question counts. -->

| Category | n | cited turns | recall@10 | FR@10 | recall@30 | FR@30 |
|---|---:|---:|---:|---:|---:|---:|
| **overall** | **1,982** | **1.42** | **0.642** | **0.593** | **0.725** | **0.674** |
| temporal | 321 | 1.17 | 0.692 | 0.664 | 0.775 | 0.748 |
| single hop | 841 | 1.07 | 0.709 | 0.692 | 0.784 | 0.772 |
| adversarial | 446 | 1.03 | 0.722 | 0.715 | 0.794 | 0.789 |
| multi hop | 282 | 3.13 | 0.361 | 0.142 | 0.503 | 0.252 |
| open domain | 92 | 2.17 | 0.319 | 0.228 | 0.362 | 0.261 |

**Multi hop recall@10 of 0.361 was 0.142 of questions with all of their
evidence.** At 30 facts it is 0.252, so three multi hop questions in four are
missing a cited turn at the largest k this harness reports.

The same questions split by how many turns they cite, whatever their category:

<!-- locomo-cited-turn-split: read by the same test, which holds every cell to
     the count behind it and the two rows to the overall row above. -->

| Questions citing | n | recall@10 | FR@10 | FR@30 |
|---|---:|---:|---:|---:|
| one turn | 1,559 | 0.712 | 0.712 | 0.783 |
| more than one turn | 423 | 0.382 | 0.154 | 0.274 |

For a question citing one turn, full recall, recall and hit are the same
number, which is why the single hop, temporal and adversarial rows barely move.

**This is a different run from the table above**, which is why overall
recall@10 reads 0.642 here and 0.643 there. The anchored baseline is from
2026-10-27 and stays the row the README quotes; nothing here re-records it.

The FR columns were computed from that run's saved per-question rows rather
than printed by it, because the run predates the metric: a row's
`full_recall@k` is 1.0 exactly when its `recall@k` is 1.0, and each was checked
against the question's cited turn count from the loader. A run from this
version on prints FR@10 in its table. FR@30, like every other k, is not
printed: it is `full_recall@30` in `--json` and on each row of `--results`.

### The attribution problem, which decides whether any of this is honest

Scoring matches what came back against the gold turns by reading a turn key out
of each result. That works here because one turn becomes one fact, so the key
survives exactly. It does not generalise, and the ways it fails all run in our
favour unless they are handled:

| system | what a result is | attribution |
|---|---|---|
| echo-mem | one stored turn | exact |
| Zep | a fact derived from several episodes | **every** source episode, via `episode_uuids` |
| Mem0 | a memory derived from one or more turns | one `turn_key`, even when several turns fed it |
| Letta | a stored passage | exact, via `tags` |
| cognee | a chunk of the graph | unverified; two routes attempted |

Two consequences are built into the scoring rather than mentioned afterwards.

**A result may name several source turns.** Crediting a Zep fact derived from
three turns to one of them scores the other two as misses on a system that
genuinely surfaced them. Measured on the fixture: recall@1 1.000 reading all
sources against 0.500 reading one. Half the recall, against a competitor.

**A system that cannot attribute a result scores null, not zero.** A zero
reports a competitor that retrieved the right content and merely could not name
its source turn as having retrieved nothing. `means` drops nulls rather than
averaging them in, and every report says which metrics were not computable and
why. `attribution_rate` sits beside the turn-keyed numbers so a low recall can
be told from a recall that was never measurable.

**And attribution can be present and wrong, which is worse than absent.** Mem0
on the fixture returned `attribution_rate` 1.000 with `recall@k` 0.000 and
`session@10` 0.750: right sessions, wrong turns, because a memory synthesised
from several turns carries one of their keys. Nothing outside Mem0 can tell
that case from a genuine miss, so its turn-keyed metrics understate it by an
unknown amount. For Mem0, `session@k`, `answer_words@k` and the judged answer
are the comparisons that carry weight.

### Write cost, which is what this project is actually about

Measured, not projected, for ours. Measured on 12 turns and extrapolated for
Zep, which is flagged as coarse until the full run replaces it:

| | turns/s | LoCoMo, 5,882 turns |
|---|---:|---|
| echo-mem | 18.9 | 310 seconds |
| Zep | 0.17 | ~9.8 hours, extrapolated |

Zep's own documentation says every episode triggers multiple LLM calls and that
write cost scales with volume, so a gap of this shape is expected; its size is
the thing worth having a number for. LongMemEval S at 246,930 turns projects to
roughly 17 days per hosted backend, which is why the full comparison is run on
LoCoMo and LongMemEval is not claimed.

Letta should look like us rather than like Zep, because inserting a passage
embeds it without running an extraction model. cognee splits the two: `add` is
cheap and `cognify` is where the model cost lands, so its `ingest` does both
and reports both. Those two predictions are written here before the runs so
they can be checked rather than adjusted afterwards.

### Retrieval is a ceiling, and the judged pass is the comparable number

Everything above is retrieval: did the turn holding the answer come back. Mem0
and Zep publish model-judged QA accuracy, which is a different measurement, and
quoting one as the other would be dishonest in the specific way that is easy to
get away with. `judge-external` produces the comparable number from a saved
results file:

- one model answers each question from **only** what that backend returned,
  never the gold answer and never the transcript, and may reply `CANNOT ANSWER`
- that outcome is counted apart from a wrong answer, because for a memory
  system "did not retrieve it" and "retrieved and misled" are different
  failures
- **two judges from different vendors** grade the identical answer string, so
  their disagreement is judge variance and nothing else
- reported as raw agreement **and** Cohen's kappa, because two judges who both
  say CORRECT 90% of the time agree 82% of the time by chance

Both prompts are constants in `src/echo_memory/eval/qa.py` and are published
with any number taken from them. A judged figure whose prompt is not published
cannot be argued with, and one that cannot be argued with is not evidence.

### Running it

The backend SDKs are **not** in this project's requirements: they pull heavy,
mutually incompatible dependency trees. Install them into a separate
environment.

```bash
python3 -m venv .venv-bench
.venv-bench/bin/pip install -e . mem0ai zep-cloud letta-client cognee
```

Credentials are read from the environment and there is deliberately no flag for
any of them, because a benchmark command ends up in a shell history and beside
a results file.

```bash
export MEM0_API_KEY=...                  # mem0
export ZEP_API_KEY=...                   # zep
export LETTA_BASE_URL=http://localhost:8283   # letta, plus a server
export LETTA_MODEL=... LETTA_EMBEDDING=...
export COGNEE_LLM_API_KEY=... COGNEE_LLM_MODEL=...

echo-memory eval-external locomo locomo10.json --backend zep \
  --json zep.json --results zep.jsonl
```

Every backend is checked **before** anything is ingested, because a four system
run that dies on the fourth for a missing key has wasted the first three, and
with Mem0 and Zep billing per write it has wasted them expensively.

Then the judged pass over the saved file, which needs two providers from
different vendors:

```bash
export ECHO_MEMORY_LLM_API_KEY=...   ECHO_MEMORY_LLM_MODEL=...
export ECHO_MEMORY_JUDGE2_API_KEY=... ECHO_MEMORY_JUDGE2_MODEL=...
export ECHO_MEMORY_JUDGE2_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai

echo-memory judge-external zep.jsonl --json zep-judged.json
```

### What is verified and what is not

Verified by a live run: the echo-mem baseline above; Mem0 and Zep end to end on
the fixture, including ingest, settle, score and render.

**Not yet run:** Mem0 and Zep on full LoCoMo; Letta and cognee against
anything, because both need a model provider and Letta also needs a server.
Their adapters are written to API shapes read off the installed SDKs, not
guessed, and are marked unverified in their own module docstrings. That
distinction is worth keeping: for both hosted backends, every assumption that
had not actually been run turned out to be wrong - Mem0's writes are
asynchronous, its `search` refuses the argument its `add` accepts, Zep creates
a duplicate graph for a repeated name, and `metadata` survives extraction in
both when the design had assumed it would not.

## BEAM, the third corpus, 2026-11-07

`eval-external beam <path>` runs [BEAM](https://github.com/mohammadtavakoli78/BEAM)
(*Beyond a Million Tokens*, ICLR 2026) through the same harness as the other
two: same scoring code, same scope-per-instance layout, same resume.

**Why a third corpus, when two already cost days to run.** Three reasons, in
order of how much they change what can be claimed here.

1. **Its questions were written by people.** 2,000 of them, human validated,
   over 100 conversations. Every number elsewhere on this page comes from
   questions derived from their own answers, which is why the section above
   says in capitals that they measure how easy that derivation is. BEAM is the
   first corpus here where a score is about retrieval rather than about the
   question generator.
2. **It goes to 10M tokens.** The four scales are 128K, 500K, 1M and 10M. This
   store's retrieval walks every active fact and there is no consolidation,
   which this page has called a limitation without ever measuring it. At 10M
   tokens it stops being a caveat and becomes the measurement.
3. **Its ten abilities are the ones this design is for.** Contradiction
   resolution, knowledge update, temporal reasoning and event ordering are
   what a bi-temporal store that supersedes rather than deletes is supposed to
   be good at, and LoCoMo barely tests them. Abstention - the answer being
   that the transcript does not say - is the tenth, and it is the one a
   retrieval-only harness cannot score at all.

### What the published BEAM numbers are worth

Two systems claim the top of this benchmark. [Mastra](https://mastra.ai/research/observational-memory-beam)
reported 83.3% at 100K and 80.6% at 1M on 2026-10-29, describing them as the
top published scores; [past.dev](https://www.prnewswire.com/news-releases/pastdev-introduces-frontier-memory-for-ai-agents-1-on-beam-the-largest-public-memory-benchmark-302899770.html)
claims 92.08%, 90.65% and 85.03% at 100K, 1M and 10M.

Both cannot be first, and the discrepancy is not a dispute about either run.
Mastra's chart footer says **scores as published**, which means their own
measurement beside other people's numbers from other harnesses, possibly with
a different answering model. That is the exact comparison this file refuses to
make, and the reason `eval-external --backend` exists: our side and theirs
through one code path or neither.

So BEAM numbers from here will be ours and ours only, with every competitor
run through this harness or absent, and a sentence saying which.

One number from the paper is worth repeating whoever measured it: a model
given the **full history** in context scores at most **25.9%** at 1M tokens.
That is the strongest available statement that a memory system is necessary at
all, and it does not come from anyone selling one.

### What is measured here, and what needs the judged pass

Retrieval, as everywhere else on this page: did the cited turn come back.
BEAM's gold evidence is in `source_chat_ids`, spelled three different ways
across the ten abilities - a flat list of ids, a mapping whose values are
lists, and strings like `"chat_id: 58"` - and the loader reads all three.

**Abstention cannot be scored this way and is not scored as a miss.** There is
no turn to retrieve, by design, so its turn-keyed metrics are recorded as
`None` and print as a dash. Reporting 0.0 there would deflate every headline
on this corpus by a tenth for a reason that has nothing to do with retrieval.
`judge-external` is where abstention is answerable, because the judged pass
can tell "the chat does not say" from a wrong answer.

Two more abilities, `instruction_following` and `preference_following`, supply
no gold answer at all: they are scored on whether a response COMPLIES rather
than on what it says. Their rubric is used as the gold text, which is honest
for the judged pass and close to meaningless for `answer_words@k`.

### Getting the file

The dataset is parquet on HuggingFace, CC BY-SA 4.0, and this harness reads
JSON. In the benchmark virtualenv:

```bash
python - <<'EOF'
from datasets import load_dataset
import json
rows = load_dataset("Mohammadta/BEAM", split="100K")
json.dump([dict(r) for r in rows], open("beam-100k.json", "w"))
EOF

echo-memory eval-external beam beam-100k.json --json beam.json --results beam.jsonl
echo-memory judge-external beam.jsonl --json beam-judged.json
```

Splits are `100K`, `500K` and `1M`; the 10M conversations are a separate
dataset, `Mohammadta/BEAM-10M`. `tests/fixtures/beam_fixture.json` is a real
row trimmed to three sessions and one question per ability, which is what the
loader's tests run against.

## Expanding to the session, measured and rejected, 2026-11-08

BEAM 100K said the failure was not finding the conversation. The right
session came back **94.5%** of the time and the right line in it **62.1%**;
on instruction following, 97.5% and 10.0%:

| ability | session@10 | hit@10 | gap |
|---|---:|---:|---:|
| instruction_following | 0.975 | 0.100 | 0.875 |
| preference_following | 0.974 | 0.308 | 0.667 |
| event_ordering | 0.828 | 0.256 | 0.571 |
| summarization | 0.894 | 0.528 | 0.367 |

The reason is in the questions. "Have I been following the approach I said I
would?" never quotes the instruction it asks about, so the instruction's own
text resembles the question less than every turn discussing the topic does.
A larger `k` cannot fix a ranking that puts the answer below everything about
its subject.

So the obvious move was to return the rest of the conversation.
`write_episode` has always taken a session and every fact records it in
`provenance.session_id`, so nothing new had to be stored.

**It made every split worse.** Same questions, same haystack, resumed rather
than re-ingested, so the only difference between the columns is the query:

| split | hit@10 off | hit@10 on | delta |
|---|---:|---:|---:|
| 100K | 0.621 | 0.514 | **-0.107** |
| 500K | 0.593 | 0.562 | -0.031 |
| 1M | 0.549 | 0.521 | -0.028 |

Including on instruction following, the ability it was built for: 0.100 to
0.030.

### Why, and what three failures finally located

A BEAM session is sixty turns or more. Expanding returns up to `LIST_DEPTH`
of them ordered by edge id, and reciprocal rank fusion hands that list a top
slot worth `1/(k+1)` exactly like a content channel's. The session was
already being found; adding fifty of its turns does not help *pick* the line,
it displaces the lines that were already right.

That is the third expansion to fail for one reason - always on, routed per
query, and now by session. The three together are what located it: **the
fusion never looks at the content again.** Any list ordered by something
other than the query spends a top slot on a fact nothing scored. The answer
is not a fourth list; it is to look at the content once more at the end,
which is what the rerank does.

`expand_sessions` ships off and is kept with its numbers, like salience and
routed expansion, so the next person to have this idea finds the experiment.

## Reproducing any of it

Point the two external benchmarks at a scratch database. They write real facts
through the real code path, so anything they touch is indistinguishable from
ordinary memory afterwards, and `eval-external` refuses to start when the
target database holds facts outside its own scopes.

```bash
echo-memory eval                   # retrieval quality against your own store
echo-memory eval --context         # what a recall costs against injecting everything
echo-memory eval --context --sweep # the same, as a curve across corpus size
echo-memory calibrate              # is entity resolution trustworthy on your data
echo-memory benchmark              # write, query and digest latency
echo-memory eval-external locomo      locomo10.json      # published corpus, yours to fetch
echo-memory eval-external longmemeval longmemeval_s.json --per-type 15
```

`--json PATH` writes the machine-readable report, `--results PATH` appends each
question as it is scored so a killed run keeps what it measured, and a rerun
skips any scope already holding its full complement of facts. Neither dataset is
in this repository: both are somebody else's to license, and longmemeval_s is
278MB. `tests/fixtures/locomo_fixture.json` and
`tests/fixtures/longmemeval_fixture.json` are synthetic files in the two
schemas, which is what the test suite runs against and what to point the command
at first.

The most useful contribution to this repository is a measurement that disagrees
with one of these.

## Weighting the expansion rather than routing it, 2026-11-07

Two earlier attempts to use the graph hop failed: always on cost **-0.142 MRR**
on entity_pair, and routing it per query cut that damage by about 80% while
still gaining nothing on multi hop. The diagnosis written down at the time was
that the problem is the **fusion** rather than the walk - reciprocal rank
fusion gives every list's top slot the same value, 1/(k+1), so a list ordered
by proximity to what the query already matched spends a top slot on a fact the
query did not ask for.

That diagnosis is testable: give the expansion list a weight. `fusion` now
takes one, `query_memory` takes `expansion_weight`, and `eval --ablate` scores
two of them beside the unweighted hop.

This author's store, `shared` scope, n=80 per shape, 2026-11-07:

| shape | measure | shipping | hop at 1.0 | at 0.5 | at 0.2 |
|---|---|---:|---:|---:|---:|
| entity_pair | MRR | 0.811 | 0.570 | 0.653 | **0.811** |
| entity_pair | ΔMRR | — | -0.2409 | -0.1578 | **-0.0002** |
| prose | MRR | 0.988 | 0.847 | 0.893 | 0.969 |
| prose | ΔMRR | — | -0.1406 | -0.0950 | -0.0187 |
| entity_single | ΔMRR | — | -0.0260 ? | -0.0263 ? | -0.0098 ? |
| multihop | recall@10 | 0.562 | **0.675** | 0.613 | 0.588 |
| multihop | ΔMRR | — | -0.0137 ? | -0.0223 | -0.0051 ? |

`?` marks an interval containing zero. The entity_pair interval at 0.2 is
`[-0.0070, +0.0068]`, which is as close to "no effect" as this harness can
report.

### What this establishes

**The weight is a dial between the two effects, and the damage can be dialled
out entirely.** At 1.0 the hop costs a quarter of a point of MRR on
entity_pair and raises multi hop recall@10 by 0.113. At 0.2 it costs nothing
measurable anywhere and raises multi hop recall@10 by 0.026. So the first half
of the diagnosis was right: the harm came from the fusion treating an
expansion list as an equal ranker, and it goes away when it stops.

### What it does not establish, which is the part that matters

**It still does not turn expansion into an MRR gain on the shape it was built
for.** Three attempts now - always on, routed, weighted - and multi hop MRR
has not moved outside noise in any of them. The second fact is found and
ranked badly, and weighting changes how badly rather than whether.

**Whether +0.026 recall@10 at zero MRR cost is worth having is not answered
here.** The harness bootstraps an interval for ΔMRR and not for Δrecall@10, so
the one number that might justify turning this on is the one without an
interval. Until that exists, turning it on would be choosing a configuration
on a point estimate, which is what the salience and routing experiments were
careful not to do.

So `expansion_weight` ships **off**, like every other change to what a query
returns that the eval has not endorsed, and it is kept with its numbers so the
next person to have this idea finds the experiment rather than repeating it.

### The obvious next step

Give the ablation table a bootstrapped interval on Δrecall@10. It is the same
paired resample already used for ΔMRR over a different per case statistic, and
it would decide this question rather than leaving it open.

A second one worth naming: every number above comes from questions derived
from their own answers on a 411 fact store. LoCoMo's multi hop split is 282
questions nobody derived, and it already scores this system at MRR 0.360 with
recall@10 0.361, so it has far more room to show a recall gain than this store
does. Running the three weights there is the real test.

## The derived scratchpad, measured for the first time, 2026-11-11

`retrieval/scratchpad.py` shipped with an argument and no number. The argument
is BEAM's: the LIGHT framework's ablation at 100K tokens says removing episodic
retrieval "does not change performance and it remains steady, since the
scratchpad alone suffices", and this store can derive such a block from the
graph for free rather than running a 32B model over every dialogue pair.

`eval/scratchpad_eval.py` tests that. Two decisions come before the numbers.

**Matched token spend, not matched list length.** A scratchpad is not `top_k`
of anything, so the budget is measured rather than chosen: `query_memory` runs
first, its mean answer cost becomes the budget, and `routing.fit_to_budget`
cuts the block to exactly that. Both sides then cost the same and the
comparison is about what went in rather than how much.

**Presence, not only rank.** A scratchpad's order is centrality, which is
query-independent by design, so scoring its ranking against a query scores it
on something it never claimed to do. `presence` is recall at a k above either
list's length: the answer was in what came back, or it was not. MRR and
recall@10 are reported beside it because reporting only the favourable metric
is what this harness exists to prevent.

### The corpus

Synthetic and built in `tests/integration/test_scratchpad_eval.py`: 60 live
facts over five hub entities of degree 12, 10, 9, 8 and 6 plus sixteen leaf
pairs, with five further facts written and then superseded so the live view is
not the write log. The real `all-MiniLM-L6-v2` embedder, not a test double,
because the question is whether a query-independent block can beat a real
ranker. One scope, n=60 cases, one case per live fact.

### At matched spend

Both shapes, n=60. The block fitted 4 of the 60 live facts into the budget.

| shape | measure | query_memory | scratchpad | Δ | 95% CI |
|---|---|---:|---:|---:|---|
| entity_pair (68 tok) | MRR | 0.9639 | 0.0347 | **-0.9292** | [-0.9736, -0.8764] |
| entity_pair | recall@1 | 0.9333 | 0.0167 | | |
| entity_pair | recall@10 | 1.0000 | 0.0667 | **-0.9333** | [-0.9833, -0.8667] |
| entity_pair | presence | 1.0000 | 0.0667 | **-0.9333** | [-0.9833, -0.8667] |
| prose (67 tok) | MRR | 1.0000 | 0.0347 | **-0.9653** | [-0.9958, -0.9222] |
| prose | recall@1 | 1.0000 | 0.0167 | | |
| prose | recall@10 | 1.0000 | 0.0667 | **-0.9333** | [-0.9833, -0.8667] |
| prose | presence | 1.0000 | 0.0667 | **-0.9333** | [-0.9833, -0.8667] |

**No interval here contains zero.** At the spend one query costs, on this
corpus, the derived scratchpad is not a substitute for retrieval and the result
is not close.

### How much more context it needs

`scratchpad_eval.sweep`, entity_pair, n=60, at multiples of the 68-token
matched spend:

| spend | tokens | facts | MRR | presence | Δ presence | 95% CI |
|---|---:|---:|---:|---:|---:|---|
| 1x | 68 | 4 | 0.0347 | 0.0667 | -0.9333 | [-0.9833, -0.8667] |
| 2x | 136 | 10 | 0.0488 | 0.1667 | -0.8333 | [-0.9167, -0.7333] |
| 4x | 272 | 20 | 0.0600 | 0.3333 | -0.6667 | [-0.7833, -0.5500] |
| 8x | 544 | 42 | 0.0721 | 0.7000 | -0.3000 | [-0.4167, -0.1833] |
| 16x | 1088 | 60 | 0.0780 | 1.0000 | +0.0000 | degenerate, see below |

The block reaches the ranker's recall at **16x the tokens**, and at that point
it holds all 60 facts, which is the entire scope. So at parity the derived
scratchpad is not a cheaper context, it IS the "inject everything" baseline
that the context-cost section above measures recall against.

The 16x interval is `[+0.0000, +0.0000]` because both sides contain the answer
on every case, so every paired difference is exactly zero. That is a degenerate
bootstrap, not evidence of equivalence, and the honest reading is "presence is
saturated on both sides at this spend".

### What this does not establish, which is most of it

**The presence column is an identity, not a discovery.** `build_cases` makes
exactly one case per live fact, so the number of cases whose answer is in the
block is exactly the number of facts in the block, and presence is `k/n` to the
last digit in every row above: 4/60, 10/60, 20/60, 42/60, 60/60. That holds
whatever order the block is in.

So **this experiment cannot credit or discredit centrality ranking at all**. It
measures the size of the block and the spread of the question set, and nothing
about which facts were chosen. That is the single biggest weakness of the
measurement and it is a property of deriving questions from their own answers,
which is the caveat the shape table at the top of this file already carries.

**It is also the wrong question distribution for BEAM's claim.** LIGHT's
ablation runs over a dialogue whose questions concentrate on a few salient
facts; one case per fact, spread evenly, is the distribution least favourable
to any query-independent block. This refutes the strong reading of "the
scratchpad alone suffices" for an evenly spread question set, and says nothing
about a concentrated one.

**Latency was not measured.** A scratchpad is one indexed query with no
embedding call; an answer is an embed plus two candidate queries plus a
fusion. Tokens were matched, wall clock was not, and the scratchpad is cheaper
on the axis that was not measured.

**The 8x row moves between seedings.** It read 43 facts and presence 0.7167 on
one run and 42 and 0.7000 on the next. `scratchpad` breaks centrality ties by
`t_valid DESC`, which is the write second, so which facts tie depends on how
fast the seed ran. Every other row was identical across runs. A rerun against
one existing store is fixed, which is what `scratchpad.py` claims; a reseed is
not.

**The intervals are optimistic**, for the reason `compare` states: cases are
resampled one at a time and these cases share entity names and hub entities, so
a cluster bootstrap would be wider.

### What to do about it

Nothing yet, to `scratchpad.py`. These numbers say it is not a retrieval
substitute at retrieval's budget on an evenly spread question set, which is not
the same as saying it is useless: it is still a zero-model-call block that
cannot drift from the store and cannot carry a superseded version, which is
what a session-start primer wants and is not what this measured.

The measurements that would settle it, in order of value:

1. **The query-scoped form.** `scratchpad(about=[...])` is the version that
   could plausibly win, and it is unmeasured here because it needs query terms
   resolved to entity names and `about` matches names exactly while
   `prompt_terms` lowercases and splits. That is a resolution problem, not a
   parameter.
2. **A question set nobody derived from its own answers.** LoCoMo's 282
   multi-hop questions break the `k/n` identity above, because several
   questions can share an answer and most facts answer none.
3. **A concentrated question set**, which is the distribution LIGHT's ablation
   actually ran on, and the only one in which a centrality-ordered block has a
   mechanism to win.

## Telling the caller a recall came back thin, measured and rejected, 2026-12-13

The most common criticism of a memory layer is that a miss is silent: the
answer is not in the returned facts, the agent cannot tell, and it proceeds as
though the constraint it needed does not exist. The obvious fix is to return a
verdict alongside the facts - "this recall looks thin" - so the agent knows to
widen or ask.

**It cannot be built from anything a caller can see.** Calibrated on
`locomo_hop`, the full LoCoMo ingest, against ground-truth `hit@10` for all
1,982 questions. Every read was re-run and only caller-visible quantities were
recorded: the top score, the median score, how many channels agreed, and how
many facts came back.

n=1,982, hit=1,385, miss=597, base hit rate 0.699. AUC is the probability that
a random hit scores above a random miss; 0.5 is a coin flip. Intervals are
4,000-sample bootstrap percentiles over the full set.

| signal | AUC | 95% CI | hit mean | miss mean |
|---|---:|---|---:|---:|
| gap (top - median) | 0.552 | [0.523, 0.579] | 0.176 | 0.164 |
| top score | 0.546 | [0.517, 0.574] | 0.582 | 0.567 |
| median score | 0.506 | [0.478, 0.535] | 0.406 | 0.403 |
| channel agreement | 0.498 | [0.484, 0.512] | 0.143 | 0.156 |
| count returned | 0.498 | [0.496, 0.499] | 9.969 | 10.000 |

Two of those intervals clear 0.5, so the score signals are not *literally*
chance. They are still useless, and the operating point is how you see it. At
the single best threshold available anywhere in the sweep:

```
top score < 0.41  ->  flags 100 of 1,982 queries
                      45.0% of those are real misses, against a 30.1% base rate
                      catches 7.5% of all misses
```

A warning that stays silent for 92.5% of real misses and is wrong more than
half the time it fires is worse than no warning, because it teaches the caller
that silence means safety. A 1.5x lift over the base rate is not a verdict.

**Channel agreement is the surprising one.** It was the signal most expected to
work - a fact found by vector, lexical and graph channels together ought to be
more trustworthy than one found by a single channel - and it points the **wrong
way**: missed queries averaged 0.156 agreeing channels against 0.143 for hits.

**What this does not rule out.** `returned < asked_for` is a fact about the
store rather than a prediction about the answer, and it stays available. This
corpus cannot test it: only **6 of 1,982** queries returned fewer facts than
they asked for, so the short-answer case is untested here rather than
disproven.

**Why this is in the benchmarks file rather than quietly dropped.** The feature
was specified, the threshold was going to be chosen by hand, and the
calibration is the only reason it was not. An invented threshold would have
shipped a confident label over noise, and nothing downstream would have
contradicted it. Retrieval confidence estimation is an open problem; the
honest position is that our output currently contains no signal that predicts
its own failure, and that measuring it was cheaper than believing it.


## What the LoCoMo ingest leaves behind, 2026-12-12

Every LoCoMo figure above is produced by an ingest that writes one fact per
turn, `speaker --said--> utterance`. Nobody checked what graph that leaves
until now. Measured directly on the ingested store:

```sql
SELECT count(*) FROM public.graph_node;               -- 5,902
SELECT count(*) FROM public.graph_edge;               --  5,882
SELECT count(DISTINCT relation_type) FROM graph_edge; --      1  ("said")
```

Degree over live edges: **5,882 of 5,902 nodes have degree 1**, and the
maximum is 346.

That is a **star, not a graph**: roughly twenty speaker hubs, each with
hundreds of degree-1 utterance leaves. No two utterances are connected except
through a speaker. One hop from an utterance reaches only its speaker; two
hops reaches all 346 other things that speaker said.

**Three consequences, all of which were being missed.**

1. **Graph expansion cannot help here, so testing it is vacuous.** A routed
   run scored overall recall@10 0.632 against 0.642 and multihop 0.353
   against 0.361 - small negatives that read as a refutation of the hop, but
   the hop had nothing to walk. `needs_expansion` fires when two named
   entities exist with no edge between them, and this store holds no entity
   nodes at all, only speakers and utterances.
2. **Every LoCoMo number in this file measures a flat vector and BM25
   retriever.** recall@10 0.643, multihop 0.361 and the per-category table are
   all the non-graph path. The graph is inert in them. Against Mem0 and
   Zep/Graphiti, who extract entities and build real graphs at write time,
   this compares our non-graph path to their graph path.
3. **It also explains why three embedders landed within 0.006 AUC.** With no
   structure, the benchmark is pure text similarity, so the embedder is the
   whole system.

**The ingest is not wrong**, and this is not a bug report against it. Its
docstring records the two hard-won reasons for the shape: without a
per-utterance node every turn by one speaker supersedes the last and a
conversation collapses to a single fact, and without asserting the speaker new
two close speaker embeddings are flagged ambiguous and every fact touching the
second is deferred. Both failures were found the expensive way. What was never
checked is what the resulting graph looked like.

**Production does not look like this.** A same-day claim that it did was
wrong: 2,084 of 3,167 nodes in the measured store were `benchmark:scratch`
fixtures, degree-1 by construction. Excluding them, real agent memory reads
1,083 nodes, 1,020 facts, **582 relation types**, median degree 1, mean 1.76,
30.0% of nodes at degree 2 or more, 142 at degree 3 or more, and a maximum of
40. Three times the connectivity first reported, and a real connected core.

**How to apply this.** Before attributing a benchmark result to a feature,
check the feature is reachable in that run. One query settles it:
`SELECT relation_type, count(*) FROM public.graph_edge GROUP BY 1`, plus a
degree histogram.


## Do agents reuse relation names for the same slot? 2026-12-14

Supersession keyed on `(subject, relation)` retires an old value only when the
new fact uses the same relation name. Relation names here are free text from
the calling model, so this was measured before building on it (#298).

**Where.** The maintainer's live store, read-only, two real user scopes:
`user:ayush:agent:claude-code` and `user:ayush:shared`. `benchmark:scratch` and
every other non-user scope are excluded. Live facts are `public.graph_edge`
rows with `t_invalid IS NULL`; a subject is the start node.

### 1. Mechanical counts, no judgement

| scope | live facts | distinct names | used exactly once | after inflection | after inflection and `X_by` |
|---|---:|---:|---:|---:|---:|
| agent:claude-code | 509 | 302 | 231 (76.5%) | 289 | 280 |
| shared | 493 | 334 | 271 (81.1%) | 323 | 313 |

The two scopes together hold 582 distinct names over 1,002 facts.
"After inflection" lowercases, splits on separators, drops a leading
`is`/`was`/`has`, and strips simple suffixes, so `fixes`/`fixed`,
`relates_to`/`related_to` and `blocked_by`/`was_blocked_by` collapse (13 classes
covering 26 names, and 11 covering 22). Also dropping a trailing `_by` merges 18
classes per scope, but those extra merges join a name to its **inverse**
(`fixes`/`fixed_by`, `governs`/`governed_by`), which on one subject point in
opposite directions, so the last column overstates what normalisation can
safely do. Normalisation removes at most about 4% of the names; the scatter is
in the vocabulary, not the spelling.

Top 20 by count. claude-code: `fixes` 18, `decided` 15, `status` 12,
`requires` 11, `uses` 9, `relates_to` 9, `governs` 8,
`already_fixed_confirmed` 8, `implemented_in` 7, `added_to` 6, `blocked_by` 6,
`caused_by` 6, `extends` 6, `constrains` 5, `implements` 5, `shipped` 5,
`describes` 5, `gotcha` 5, `caused` 4, `fixed_by` 4. shared: `builds` 17,
`describes` 16, `constrains` 11, `fixed` 8, `governs` 8, `blocks` 7,
`lesson_from` 6, `part_of` 6, `applies_to` 5, `broke` 5, `governed_by` 4,
`caused_bug_in` 4, `gotcha_in` 4, `guards` 4, `defines` 4, `led_to` 4,
`demonstrates` 4, `targets` 3, `corrects` 3, `recurs_in` 3.

### 2. Labelled: same slot or not

**Frame.** Every subject carrying two or more distinct relation names: 97
subjects (41 and 56), 371 name pairs. The issue asked for a sample of 200
subject groups; the population is smaller, so this is a **census**. Seed 298
fixed the labelling order and the agreement draw.

**Rule, written before labelling.** A pair is SAME SLOT when both names
describe the same attribute of the subject with the subject in the same role,
so that a writer restating either fact could plausibly have used either name
and a cardinality declared on one ought to cover the other. Tense variants and
paraphrases qualify; a name and its inverse do not. Judged from the names and
the facts they carry on that subject. Cardinality is not part of the rule. Any
doubt resolves to DIFFERENT, which can only raise the reuse rate, so the
labels err toward #256 proceeding. A slot is the transitive closure of SAME
pairs on one subject.

**Result.** 33 of 371 name pairs are SAME, forming 17 slots written under two
or more names.

- **Reuse rate**: of the (subject, slot) occurrences holding two or more facts,
  the share that used one relation name throughout. **4 of 21 = 0.190, 95%
  bootstrap interval [0.050, 0.353]** (10,000 resamples of the 97 subjects).
  Per scope 2 of 11 (0.182) and 2 of 10 (0.200).
- The frame leaves out 3 subjects that hold 2+ facts under a single name, which
  count as reuse by construction. Adding them gives 7 of 24 = 0.292
  [0.130, 0.476]. That is the most favourable reading available.
- **Same-slot fact pairs under more than one name**: 58 of 216 (0.269). This
  pair-weighted figure is dominated by one 17-fact slot written under one name
  (136 of the 216 pairs); without it, 58 of 80 (0.725).

**Agreement.** 40 pairs drawn at random from the 371 were re-labelled by a
second labeller given only the rule and the facts, not the first labels: 37 of
40 agree (0.925), Cohen's kappa 0.68. The draw held 6 SAME by the first pass
and 5 by the second, 4 of them shared. All three disagreements are close
paraphrases of a user directive or a specification; taking the second
labeller's side on all three moves the reuse rate to at most 0.211.

**Most common synonym clusters** (relation names only, each seen once):
`fifth_revision_review ~ fourth_revision_review ~ third_revision_review ~
review_finding ~ updated_review_finding`; `decided ~ instructed ~ requires ~
states`; `deployed_as ~ never_deployed_to ~ reapplied_to`;
`now_current_on ~ stale_on`; `has ~ status`; `prioritizes ~ targets`;
`central_lesson ~ presentation_direction`; `led_to ~ resulted_in`;
`caught ~ found_real_bug_in`; `caused_bug_in ~ recurs_in`;
`constrains ~ governs_reuse_in`; `reorganised ~ restructured`;
`follows ~ implements`; `models ~ renders`; `finding ~ gotcha`;
`prefers ~ wants`; `hardening_round ~ hardening_round_3`. The ones that are
single-valued, where supersession would actually matter (`now_current_on ~
stale_on`, `has ~ status`, `deployed_as ~ never_deployed_to`, `prioritizes ~
targets`), are exactly the ones a later fact meant to correct an earlier one,
and each correction used a new name.

### 3. Decision, by the rule fixed in #298

**Reuse is 0.190 [0.050, 0.353], below 0.8, and the interval does not reach
0.8; the most favourable reading's upper bound is 0.476.** #256 needs a
relation alias table per scope before supersession on `(subject, relation)`
does anything, and the write tool must show agents the scope's existing names
before they write. For 0.8 to be reached, 16 of the 17 multi-name slots would
have to be labelling errors.

A second finding the decision rests on: only 24 (subject, slot) occurrences
in 1,002 facts hold more than one fact at all. 699 of the 799 subjects (366 of
410 and 333 of 389) carry exactly one fact, so supersession of any kind has
little to act on in this store today.

**What this does not show.** One maintainer's store, two scopes, about 1,000
facts, written almost entirely by one kind of agent (Claude Code) under one
tool description. It does not say how another model, a tool description that
lists existing names, or a store with more repeated subjects would behave, and
17 multi-name slots is a small count. The labelled rows contain private fact
text and are kept outside the repository; only aggregates and relation names
are recorded here.

**Reproducing the mechanical part.**

```sql
SET default_transaction_read_only = on;
SELECT group_id, count(*) AS facts, count(DISTINCT relation_type) AS names
FROM public.graph_edge
WHERE t_invalid IS NULL AND group_id LIKE 'user:%'
GROUP BY 1;

-- subjects in the labelling frame
SELECT group_id, start_id, array_agg(DISTINCT relation_type)
FROM public.graph_edge
WHERE t_invalid IS NULL AND group_id LIKE 'user:%'
GROUP BY 1, 2
HAVING count(DISTINCT relation_type) >= 2;
```
