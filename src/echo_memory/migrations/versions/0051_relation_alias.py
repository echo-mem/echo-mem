"""a relation name can be declared another name for the same slot, per scope

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-15

A declaration of `single` (0050) keys on (subject, relation name), and the
name is free text a calling model chose. #298 measured how often writers
reuse one name for one slot on the maintainer's store: 0.190. In every
single-valued cluster it found, the later fact - the correction - used a new
name (`stale_on` then `now_current_on`), so the write supersession exists for
is exactly the one that escapes it.

This table lets a writer say so. One row says `alias` names the same slot as
`canonical` in this scope, and from then on a single-valued key reads through
it: a new value written under either name retires the live value under the
other. The facts keep the name they were written with.

## Shape

One row per (group_id, alias). An alias has one canonical, so two writers
cannot give it two. A canonical is never itself an alias and an alias is
never a canonical: the code refuses both, so the mapping is one step deep
and a reader never follows a chain.

No row means a name is its own slot, which is what every name was before
this migration. The table starts empty and nothing is backfilled.

`declared_by` and `declared_at` for the reason 0050 gives: an alias changes
what later writes retire, and the first question about a retired fact is
who decided two names were one.

## Audit

`relation_aliased` and `relation_unaliased`, for 0050's reason: the row
answers "who declared this" only while it exists. The downgrade leaves the
labels, as 0026 explains.
"""

from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """CREATE TABLE public.relation_alias (
               group_id text NOT NULL,
               alias text NOT NULL,
               canonical text NOT NULL,
               declared_by text NOT NULL,
               declared_at timestamp with time zone DEFAULT now() NOT NULL,
               CONSTRAINT relation_alias_pkey PRIMARY KEY (group_id, alias),
               CONSTRAINT relation_alias_not_itself CHECK (alias <> canonical)
           )"""
    )
    op.execute(
        "ALTER TYPE public.audit_mutation_type "
        "ADD VALUE IF NOT EXISTS 'relation_aliased'"
    )
    op.execute(
        "ALTER TYPE public.audit_mutation_type "
        "ADD VALUE IF NOT EXISTS 'relation_unaliased'"
    )


def downgrade() -> None:
    # The two enum values stay; see the docstring.
    op.execute("DROP TABLE IF EXISTS public.relation_alias")
