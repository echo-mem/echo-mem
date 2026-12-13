"""a relation can be declared single-valued, per scope

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-14

Writing (Alice, employed_by, Acme) and then (Alice, employed_by, Globex)
leaves both facts live. The identity key of a fact is (group_id, source,
target, relation_type), so a new TARGET is a new fact rather than a new value
of an old one, and nothing retires the employer Alice no longer has. Every
current-time read then returns both, and the reader has to guess.

The store cannot tell `employed_by` from `knows` by looking: relation names
are free text chosen by a calling model. Guessing which relations hold one
value at a time is the thing arXiv 2610.10265 measured as worse than not
retiring at all once the guess is wrong 1-7% of the time (Table 10: 0.275 to
0.342 of current values lost). So it is declared, by whoever owns the scope,
once per relation, and this table is where the declaration lives.

## Why a table and not a column on the fact

A declaration is a statement about a relation in a scope, not about one
write. Carried per fact, two writers could disagree about the same relation
in the same scope and the store would hold both answers. One row per
(group_id, relation_type) cannot.

## What is absent means

No row means multi-valued, which is exactly what every relation was before
this migration. The table starts empty and nothing is backfilled, so no
existing store changes behaviour by upgrading.

`declared_by` is the agent id that made the declaration and `declared_at`
when, because a declaration changes what later writes retire and the first
question about a retired fact is who decided that relation held one value.
"""

from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE public.relation_cardinality (
               group_id text NOT NULL,
               relation_type text NOT NULL,
               cardinality text NOT NULL,
               declared_by text NOT NULL,
               declared_at timestamp with time zone DEFAULT now() NOT NULL,
               CONSTRAINT relation_cardinality_pkey
                   PRIMARY KEY (group_id, relation_type),
               CONSTRAINT relation_cardinality_cardinality_check
                   CHECK (cardinality IN ('single', 'multi'))
           )"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.relation_cardinality")
