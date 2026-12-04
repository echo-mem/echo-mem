"""record which model produced the vectors in this store

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-04

The embedding columns have been `vector(384)` since migration 0001, and
`KNOWN_384` refused every other width, so until now the answer to "which model
produced these vectors" was "one of five, all the same shape". That made the
question not worth asking.

`echo-memory embedding set` changes the width, so it is worth asking now, and
the store is the only place that can answer it. Neither the environment nor
the code knows: `ECHO_MEMORY_EMBEDDING_MODEL` says what the next write will
use, which is exactly not the same thing as what the rows already hold.

## Why a mismatch has to be visible rather than merely unlikely

Vectors from two models in one column do not error. They rank worse than
either model would on its own, by an amount nobody can see without running an
eval, and the condition persists until somebody re-embeds. `reindex`'s own
docstring records the last time this happened, when entity names started being
prepended to the embedded text and old rows carried vectors of the fact alone.

So the row below is written by the command that changes the model, and read
back by the command that reports on it. A store whose `model` does not match
the running configuration is reporting a re-embed that did not finish.

## Why the width is NOT stored here

It is already in the catalogue: pgvector keeps the declared dimension in
`pg_attribute.atttypmod`, which is the column's own truth rather than a copy
of it. A second copy would be a thing that can disagree with the schema, and
the whole point of this table is to make a disagreement visible, not to add
another one.

The seeded default is `all-MiniLM-L6-v2`, because that is what every store
reaching this migration was necessarily using: it is the only default the code
has ever had, and the other four permitted names are the same width, so a
store that chose one of them re-states it with `embedding set` and loses
nothing but an inaccurate row it never had before.
"""

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE public.embedding_model (
            singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
            model TEXT NOT NULL,
            set_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            reembedded_at TIMESTAMPTZ
        )
    """)
    # One row, enforced by the primary key rather than by every caller
    # remembering to. A settings table that can hold two rows eventually holds
    # two rows, and then the question "which model" has two answers.
    op.execute(
        "INSERT INTO public.embedding_model (model, reembedded_at) "
        "VALUES ('all-MiniLM-L6-v2', now())"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS public.embedding_model")
