"""a fact now records when it was learned, not only when it was true

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-04

A fact has carried two instants since 0001: `t_valid` and `t_invalid`, the
window in which the world matched it. `as_of` reads that window, which is how
this store answers "what was believed in March".

Except it does not answer that. It answers "what was TRUE in March", and the
two differ exactly when they matter most:

    the price changed on 1 March and we were told on 4 December
    the fact was wrong from the day it was written and we found out today

Valid time alone cannot express either. Correcting a mistake and recording a
change of the world produce the identical pair of timestamps, so an audit
that asks "when did this store start believing the wrong thing" has nothing
to read. That is the question a compliance review asks, and this project
already ships an erasure path and a compliance posture that invite it.

So every fact gains `t_created` and `t_expired`: when this store began
asserting it, and when it stopped. Four fields, which is what a bitemporal
record actually is and what Zep's Graphiti has carried while this project has
been claiming bitemporality on two.

## The backfill is exact, not a guess

Every fact written before this migration had `t_valid` set to `int(time.time())`
at the moment of the write, by `write_episode`, with no way for a caller to
pass anything else. `_invalidate_edge` did the same for `t_invalid`. So for
all existing data, transaction time and valid time ARE the same instant, and
copying one onto the other is a statement of what happened rather than an
approximation of it.

That stops being true for facts written after this, which is the point.

## Two columns, beside the two that were already there

`t_valid` and `t_invalid` are `bigint` columns on `public.graph_edge`, and the
read path, the audit trail, the bundle exporter and the eval harness all
address them there. Their transaction-time counterparts go in the same place
and the same type, so one concept has one representation. When this migration
was first written the graph was still an AGE property map and this section
argued for putting them in the properties for exactly the same reason; the
reason outlived the storage.

`t_created` is NOT NULL, which is a deliberate choice about what happens when
code older than this schema writes to a store that has it. A fact always has
an instant at which this store began asserting it - there is no such thing as
a fact nobody ever asserted - so a nullable column would be a shape that
cannot occur, kept for the benefit of a writer that should not be running. An
old client's write fails loudly on the constraint instead of storing a fact
that no `known_at` query can ever see.

"""

from alembic import op

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """ALTER TABLE public.graph_edge
               ADD COLUMN t_created bigint,
               ADD COLUMN t_expired bigint"""
    )
    # Exact, not a guess: see the docstring. Every fact written before this
    # had t_valid stamped by write_episode at the moment of the write, with
    # no way for a caller to pass anything else, so transaction time and
    # valid time ARE the same instant for all existing data.
    op.execute(
        "UPDATE public.graph_edge SET t_created = t_valid, t_expired = t_invalid"
    )
    op.execute(
        "ALTER TABLE public.graph_edge ALTER COLUMN t_created SET NOT NULL"
    )
    # Indexed for the same reason the valid-time pair is: a read that filters
    # on these has to find them without walking the scope. Scope first, like
    # every other index on this table, because every query is scoped.
    op.execute(
        """CREATE INDEX IF NOT EXISTS graph_edge_tcreated_idx
               ON public.graph_edge (group_id, t_created)"""
    )
    op.execute(
        """CREATE INDEX IF NOT EXISTS graph_edge_texpired_idx
               ON public.graph_edge (group_id, t_expired)
             WHERE t_expired IS NOT NULL"""
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS public.graph_edge_texpired_idx")
    op.execute("DROP INDEX IF EXISTS public.graph_edge_tcreated_idx")
    op.execute(
        """ALTER TABLE public.graph_edge
               DROP COLUMN IF EXISTS t_expired,
               DROP COLUMN IF EXISTS t_created"""
    )
