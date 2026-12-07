"""an unconditional index on FACT.id, which the mirror needs on every write

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-07

`graph.mirror.reconcile` runs inside every `write_episode` transaction. Two
of its statements look up AGE facts by id, and both were scanning the whole
deployment's fact history to do it.

The cause is an asymmetry in what AGE's label tables carry.
`echo_memory."Node"` has `node_id_idx btree (id)`. `echo_memory."FACT"` has
only:

    fact_active_id_idx btree (id) WHERE (properties ->> '"t_invalid"') IS NULL

which is PARTIAL. Label tables inherit from `_ag_label_edge`, and Postgres
does not inherit indexes, so the parent's key buys nothing.

## What that cost, measured on 50,000 edges across 20 scopes

`_EDGE_FORGET` is an anti-join, and an anti-join has to prove absence over
every row, so a partial index cannot serve it:

    Delete on graph_edge (actual time=9.188..9.190 rows=0)
      ->  Hash Right Anti Join
            ->  Seq Scan on "FACT" e (rows=50000)
                  Buffers: shared hit=1999

`_EDGE_UPSERT`'s first pass is worse in a subtler way. `reconcile_edges`
runs the retirement pass first, and `t_invalid IS NOT NULL` is the exact
complement of `fact_active_id_idx`'s predicate, so the planner falls to
`fact_group_tinvalid_idx` and reads every retired fact in every tenant to
find five ids:

    Bitmap Heap Scan on "FACT" e
      Filter: (id = ANY ('{...five ids...}'))
      Rows Removed by Filter: 8996
      Buffers: shared hit=2029

With an unconditional index both become index scans:

    _EDGE_FORGET   1999 -> 18 buffers,  9.212 ms -> 0.384 ms
    _EDGE_UPSERT   2029 -> 14 buffers,  2.684 ms -> 0.014 ms

Both numbers grow with the size of the whole store rather than the scope, so
the cost was being paid by every tenant for every other tenant's history.

## Why here and not in 0039

0039 indexed the relational tables it created. This indexes an AGE label
table, which nothing had needed to do before: until `mirror.py` existed,
nothing looked a fact up by raw id outside a Cypher MATCH, and AGE's own
planner path uses the partial index for the live case that Cypher mostly
asks about.

The index goes when AGE does, in the same migration as `DROP EXTENSION age`.
"""

from __future__ import annotations

from alembic import op

from echo_memory.infra.db import GRAPH_NAME as GRAPH

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        f'CREATE INDEX IF NOT EXISTS fact_id_idx ON {GRAPH}."FACT" (id)'
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {GRAPH}.fact_id_idx")
