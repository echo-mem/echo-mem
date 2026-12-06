# Plain Postgres: Echo Index and Echo Graph as the whole storage layer

The goal is one sentence long. **echo-mem should run on any Postgres**, with no
extension that a managed provider might not offer and no component whose
failure modes we cannot fix ourselves.

Today it needs two extensions, and both of them are where the incidents come
from.

| extension | what it does for us | what it costs us |
|---|---|---|
| Apache AGE | the property graph | corrupts its labels under concurrent writers; its Cypher writes do not fire triggers; `graphid` mismatches fail silently rather than loudly; every migration touching it must set `search_path` itself or break |
| pgvector | `vector(384)` storage and an HNSW index | an index the planner cannot combine with our scope predicate, which cost two thirds of retrievable rows at 0.05% selectivity |

Both also force a custom Postgres image. RDS, Aurora, Cloud SQL, Neon and
Supabase all lack AGE, so today a customer cannot bring their own database.
That is the largest consequence on this page and it has nothing to do with
speed.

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
| E | 48 Cypher statements become SQL | no `cypher(` left in `src/` |
| F | 8 `graphid` columns become `bigint` | values unchanged; attestation digests still verify |
| G | `DROP EXTENSION age` | `graphlock.py` and `graph_gate.py` deleted; stock Postgres image |
| H | `DROP EXTENSION vector` | embeddings stored as raw bytes; no `<#>` left |

## What does not change

Fact ids. `fact_id` is public API: customers hold them, `echo-memory why`
takes them, and `audit_entry.affected_edge_ids` and
`read_event.returned_fact_ids` are history nobody can rewrite. Migration 0039
preserves every id exactly through `::text::bigint`, so the type changes and
the number does not. Attestation digests are computed over values, not types,
so an existing chain still verifies.
