"""re-seed the graph id sequences against AGE's counter, not just the rows

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-08

0039 created `public.graph_node_id_seq` and `public.graph_edge_id_seq` and
seeded each from `max(id)` of the table it had just backfilled. That is
correct for every row that exists and wrong for one that does not, which is
the case this migration exists for.

Every node and every fact in every store carries an id AGE minted. Dropping
the extension takes that minting away, and eleven columns across nine tables
point at those values - `fact_embedding.edge_id`, `fact_attestation.edge_id`,
`audit_entry.affected_edge_ids`, `node_embedding.node_id` and the rest - so
whatever mints the next id has to agree with what minted the last one, and
`max(id)` is not enough to know what that was.

## The encoding is kept, deliberately

A graphid is `label_id << 48 | counter`. Measured on this schema:

    ag_label: Node id 3, FACT id 4
    (3::bigint << 48) | 1 = 844424930131969   the first node ever written
    (4::bigint << 48) | 1 = 1125899906842625   the first fact

Nothing in `src/echo_memory` decodes those bits - ids are opaque to every
reader, and only a handful of test fixtures pick literals that look like
them. So the encoding could be abandoned. It is kept for two reasons that
have nothing to do with AGE:

1. Node ids and fact ids stay in disjoint ranges, 2^48 apart. That is what
   makes `audit_entry.affected_node_id` and `affected_edge_ids` impossible to
   confuse, and it is why a number in a log says which kind of thing it is.
2. Continuing a store's existing numbering needs no translation table. A
   sequence that resumes where AGE's counter stopped produces the same ids
   AGE would have produced next, so no live store sees a discontinuity.

A sequence incrementing by 1 from `label << 48 | n` produces exactly
`label << 48 | (n+1)` until the counter overflows 2^48, which is 281 trillion
facts in one deployment.

## Seeding

The sequences already exist on any store that ran 0039, so the CREATE here is
a no-op and the `setval` is the whole content. `setval` takes the greatest of
three numbers, because any one of them alone can be wrong:

- the largest id in the relational table, which is the authority once the
  writers move, but is empty on a store that has not reconciled;
- the largest id in AGE's label table, which covers rows the mirror never
  saw;
- AGE's own counter, which is ahead of both when a transaction took an id and
  rolled back. **This is the one 0039 missed.** AGE's counter is not
  transactional, so a write that took an id and rolled back leaves the
  counter advanced with no row behind it. Seeding from the rows alone hands
  that id out again - to a different fact, while `audit_entry` is
  append-only and may already name it.

This runs while AGE is still installed, on purpose: it reads AGE's counter.
A later migration drops the extension and cannot recover these numbers.
"""

from __future__ import annotations

from alembic import op

from echo_memory.infra.db import GRAPH_NAME as GRAPH

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None

#: AGE's label ids for this graph's two labels. Read from `ag_catalog.ag_label`
#: at migration time rather than hard-coded, because a graph created in a
#: different order would number them differently.
_LABELS = (("Node", "graph_node", "node_id"), ("FACT", "graph_edge", "edge_id"))


def _seed(label: str, table: str, column: str) -> str:
    seq = f"public.{table}_id_seq"
    return f"""
    DO $$
    DECLARE
        lbl bigint;
        base bigint;
        high bigint;
    BEGIN
        SELECT id INTO lbl FROM ag_catalog.ag_label WHERE name = '{label}';
        IF lbl IS NULL THEN
            RAISE EXCEPTION 'no ag_label named {label}; cannot seed {seq}';
        END IF;
        base := lbl << 48;

        EXECUTE format(
            'SELECT GREATEST(
                 %s,
                 COALESCE((SELECT max({column}) FROM public.{table}), 0),
                 COALESCE((SELECT max(id::text::bigint) FROM {GRAPH}.%I), 0),
                 %s | COALESCE((SELECT CASE WHEN is_called THEN last_value
                                            ELSE 0 END
                                  FROM {GRAPH}.%I), 0))',
            base, '{label}', base, '{label}_id_seq')
        INTO high;

        -- is_called = true, so the next nextval() returns high + 1 and the
        -- id already in use is never handed out again.
        PERFORM setval('{seq}', high, true);
    END $$;
    """


def upgrade() -> None:
    for label, table, column in _LABELS:
        op.execute(f"CREATE SEQUENCE IF NOT EXISTS public.{table}_id_seq AS bigint")
        op.execute(_seed(label, table, column))


def downgrade() -> None:
    for _, table, _ in _LABELS:
        op.execute(f"DROP SEQUENCE IF EXISTS public.{table}_id_seq")
