# Plain Postgres: Echo Index and Echo Graph as the whole storage layer

The goal is one sentence long. **echo-mem should run on any Postgres**, with no
extension that a managed provider might not offer and no component whose
failure modes we cannot fix ourselves.

It did need two extensions, and both of them were where the incidents came
from. A fresh install now needs one; the paragraph below is why the second
one is still in the repository.

| extension | what it does for us | what it costs us |
|---|---|---|
| Apache AGE | the property graph | corrupts its labels under concurrent writers; its Cypher writes do not fire triggers; `graphid` mismatches fail silently rather than loudly; every migration touching it must set `search_path` itself or break |
| pgvector | `vector(384)` storage and an HNSW index | an index the planner cannot combine with our scope predicate, which cost two thirds of retrievable rows at 0.05% selectivity |

Both forced a custom Postgres image, and that is what a fresh install no
longer needs. RDS, Aurora, Cloud SQL, Neon and Supabase all lack AGE, so
until 2026-12-11 a customer could not bring their own database.

**That sentence names five providers on purpose and must keep doing so.**
Checked 2026-12-08 against each provider's own extension list: those five
lack AGE, and so do Render, Fly.io Managed Postgres, Timescale/Tiger, Aiven
and DigitalOcean. But **Azure Database for PostgreSQL flexible server ships
AGE** (1.5.0 on PG13 through 1.8.1 on PG18/19), as does **Alibaba Cloud
ApsaraDB RDS** (1.6.0-1.8.0). Generalising this to "no managed provider has
AGE" would be false.

Azure is worth two further notes, because they cut the same way as the rest
of this document rather than against it. AGE there is not a bare
`CREATE EXTENSION`: it needs allowlisting through the `azure.extensions`
server parameter and a library load. And Azure excludes it from in-place
major version upgrades - "the extensions `anon`, `Apache AGE`, `dblink`,
`orafce`, `postgres_fdw`, and `timescaledb` aren't supported ... when using
the in-place major version update feature" - so on the one mainstream
provider that offers AGE, depending on it pins your Postgres version.

Supabase is inferred from `supabase/postgres`'s `nix/ext/versions.json`
rather than confirmed from its documentation, and Crunchy Bridge could not
be checked at all. Both are marked as such rather than counted.
That is the largest consequence on this page and it has nothing to do with
speed.

## What is done

As of 2026-12-10 the runtime is free of both the Cypher path and the
extension: the graph is `public.graph_node` and `public.graph_edge`,
migration 0046 drops AGE, and a write and a read both work on a database
where it was never installed.

As of 2026-12-11 a FRESH install does not need it either, which is the
sentence this document opens with and the one it could not make until now.

`init-db` picks between two entry points. A database with none of our tables
and no `alembic_version` gets `migrations/baseline.sql` - the whole schema in
one script, pgvector and nothing else - and is stamped at the chain's head. A
database that already has our tables takes 0001..head exactly as before,
because every store built so far came through `CREATE EXTENSION age` at 0001
and has to keep upgrading.

The two paths have to produce the same database, and that is not a thing to
believe. `baseline.sql` is generated from a chain-built database by
`python -m echo_memory.migrations.regenerate_baseline`, and
`tests/integration/test_the_two_install_paths_agree.py` builds a database each
way in one run and compares tables, columns, types, nullability, defaults,
indexes, constraints, sequences, extensions and schemas. It fails by naming
the object that differs.

`docker/postgres.Dockerfile` still builds AGE and still must. The chain is
kept for part-way deployments, so the image that runs the test suite - which
exercises every migration from 0001 - needs the extension present. A customer
installing fresh does not.

What is still open is the chain itself: 0001..0046 remain, and a deployment
that has not upgraded yet still needs an AGE-capable server to get to head.
That is a smaller claim than the one this section used to make, and it is
about existing stores rather than about what echo-mem can run on.

## The replacement

Two libraries, already written and already measured, promoted to first-class
standalone packages:

- **Echo Index** - exact vector search over a memory-mapped, per-scope segment.
- **Echo Graph** - exact adjacency over a memory-mapped, per-scope CSR.

Neither approximates anything. At the sizes this engine actually runs at, a
contiguous `float32` scan measured 0.007 ms against pgvector HNSW's 0.29 ms on
the same 1,082 vectors, because the cost was never the arithmetic - it was heap
tuple deserialisation, varlena decoding and executor overhead, paid per row.

## They must stand alone

They are built to be lifted out of this repository and used by anyone, as a
replacement for pgvector, for Apache AGE, or for whatever else a project is
stuck with. That is not a future aspiration to design around; it is a
constraint on how they are written now.

Concretely:

1. **Top-level packages.** `src/echo_index/` and `src/echo_graph/`, beside
   `echo_memory` rather than inside it. Splitting them into their own
   repository is then `git mv` and nothing else.
2. **No import of `echo_memory`, ever.** A test enforces this.
3. **No SQL in the core.** The core takes rows from a source protocol and knows
   nothing about where they came from. Postgres, SQLite, DuckDB, Parquet and a
   list in memory are all equally valid callers. echo-mem's own bindings live
   in an adapter on echo-mem's side of the line.
4. **Neutral vocabulary.** The core has no opinion about what a row means:

   | echo-mem's word | the library's word |
   |---|---|
   | `group_id` | `scope` |
   | `edge_id` | `item_id` |
   | `t_valid` / `t_invalid` | `valid_from` / `valid_to` |
   | `causal_hint` | `edge_kind` |
   | `confidence` | `weight` |

5. **Declared dependencies.** `numpy` is imported today and is not in
   `dependencies`; it arrives transitively through `sentence-transformers`.
   A standalone package declares what it imports.
6. **Its own everything.** Errors, logging, docs, tests, and a README with a
   runnable example that does not mention memory, agents or facts.

## Stages

Each stage is shippable on its own and is proved by the existing suite, which
is the parity oracle: 1,868 tests already encode the behaviour being preserved.

| # | stage | done when |
|---|---|---|
| A | Extract `echo_index` and `echo_graph` as standalone packages | no `echo_memory` import in either; their own tests pass without a database |
| B | echo-mem binds to them through an adapter | full suite green, no behaviour change |
| C | Echo Index over `node_embedding` | entity resolution no longer uses a pgvector operator |
| D | `graph_node` / `graph_edge` maintained on every write | Echo Graph serves a current-time read |
| E | 8 `graphid` columns become `bigint` | values unchanged; attestation digests still verify |
| F | 48 Cypher statements become SQL | no `cypher(` left in `src/` |
| G | `DROP EXTENSION age` (0046) | `graph_gate.py` deleted and the write gate removed from `graphlock.py`, which survives for `lock_key` and `require_transaction`; `LOAD 'age'` out of `configure_connection` |
| H | `DROP EXTENSION vector` | embeddings stored as raw bytes; no `<#>` left |

### Why the type change comes before the rewrite

These two were the other way round in the first draft. The columns that point
at a fact - `fact_embedding.edge_id`, `node_embedding.node_id`,
`fact_attestation.edge_id` and five more - are `graphid`, while
`graph_edge.edge_id` is `bigint`. Rewrite the readers first and every one of
them spends a stage joining across that boundary, with a cast that the next
stage has to take out again. Two edits per reader, and the second one is the
kind nobody finishes.

The failure is at least loud. Tested directly:

```
SELECT '844424930131969'::graphid = 844424930131969::bigint;
ERROR:  operator does not exist: graphid = bigint
```

So a missed cast in SQL stops the query rather than quietly returning
nothing. That is not true on the Python side, where comparing a `graphid`
rendered as a string against an `int` is silently false for every row, and
has already turned a targeted delete into a full one once.

Changing the type first costs one migration and leaves both sides `bigint`
before a single reader moves.

### The one decision this ordering does not solve

`cli/merge.py` repoints an edge's endpoints, which AGE cannot do, so it
recreates the edge and deletes the original. On plain tables that becomes
`UPDATE graph_edge SET start_id =, end_id =`, which is the headline of 0039:
the id stops moving, so `fact_attestation`, `fact_evidence`,
`fact_verification`, `causal_hint_scan` and the two id arrays stop being
orphaned by every merge.

But `graph_edge_active_uniq` is `UNIQUE (group_id, start_id, end_id,
relation_type) WHERE t_invalid IS NULL`, and merging B into A when both hold
a live edge of the same type to the same node C now produces two identical
live rows. AGE permitted that; the index does not. It is deterministic rather
than a race, and `merge.py` has no handler because it could not previously
happen.

Decision: **supersede the older of the two by `t_valid`, setting its
`t_invalid` to the wall-clock time of the merge.** Refusing the merge would
leave the user with no way forward and no obvious remedy, and superseding is
what this engine already means by retiring a claim without deleting it.

The instant matters, and the obvious choice is wrong. Setting `t_invalid` to
the survivor's `t_valid` fails twice:

- **Zero-width intervals.** `t_valid` is second-granularity and ties are
  common enough that `query_memory` carries a comment about them. When both
  edges share a `t_valid`, that rule produces `t_invalid == t_valid`, and the
  live clause excludes the edge at *every* instant: `t_valid <= as_of` fails
  below it, `t_invalid > as_of` fails at and above it. The fact does not
  retire, it becomes retroactively invisible.
- **It rewrites answers already given.** It asserts the fact stopped being
  true at a moment nobody decided anything, which changes what an as-of read
  returns for a moment already recorded in `read_event.returned_fact_ids`.

The merge's own timestamp says the true thing - this stopped being current
when we merged these entities - and cannot collide with `t_valid`.

Two more things this needs, neither optional:

- **An advisory lock.** `write_episode` takes
  `pg_advisory_xact_lock(hashtext('episode|' || group_id))` before writing;
  `merge.py` takes no lock at all, and the unique index makes that
  observable where AGE did not.
- **A `fact_superseded` audit entry.** `merge.py` currently writes a single
  `entity_resolved` row for the whole merge, so a fact retired this way would
  leave no supersession in the log - the one place somebody would look for it.

Attestation is unaffected, which is worth stating because it is the scary
part: `canonical()` excludes `t_invalid` precisely so that supersession
cannot fail verification, and `entity_resolved` is already in
`REWRITES_A_FACT`, so the endpoint change is explained too. Nothing in the
chain moves.

## What does not change

Fact ids. `fact_id` is public API: customers hold them, `echo-memory why`
takes them, and `audit_entry.affected_edge_ids` and
`read_event.returned_fact_ids` are history nobody can rewrite. Migration 0039
preserves every id exactly through `::text::bigint`, so the type changes and
the number does not. Attestation digests are computed over values, not types,
so an existing chain still verifies.
