"""a per-scope counter that says whether the graph has changed since a build

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-07

Echo Graph decides whether its CSR may answer by asking `fresh_as_of(moment)`,
which is `moment <= watermark`. `build_graph_scope` records that watermark
WATERMARK_LAG seconds BEHIND its snapshot, and `causality._causal_step` asks
about `int(time.time())`. So a current-time read is stale by at least sixty
seconds by construction, and always will be.

That was measured rather than reasoned about. Instrumented on 2026-12-07 over
`test_trace_cause_through_graph.py`, the CSR was consulted 94 times across 16
passing tests and served 0 of them. The tests passed because when the reader
returns None the caller falls back to SQL - the same SQL the comparison half
of each test had already run - so sixteen green tests were comparing SQL
against itself.

Backdating is correct for Echo Index. It makes the segment and the delta
OVERLAP rather than abut, so a transaction that began before the snapshot and
commits after it, carrying a `t_valid` earlier than the snapshot, lands in one
half or the other instead of neither. A duplicate is cheap; a hole is not.

A traversal has no delta to overlap with. One edge added after the build can
join two components, creating a path that no post-filter can invent, so the
reader refuses rather than patches. Backdating therefore buys the graph
nothing and costs it every current-time read.

The honest question for a traversal is not "is this moment before the
watermark" but "has anything changed since the build", and that is exact
rather than approximate. This column answers it.

## Why a new column rather than `write_episode_count`

`group_state.write_episode_count` already exists and already counts, and using
it would have been one line. It counts `write_episode` calls only. `cli/merge`,
`cli/reattribute`, `cli/unmerge`, `cli/infer_causal` and `exchange/importer`
all change the graph without touching it, so a CSR built before any of them
would keep its epoch, keep testing fresh, and serve answers from a graph that
has moved. That is strictly worse than today, where it serves nothing: a
structure that is never used is a missed optimisation, and one that is used
when stale is a wrong answer.

`graph_epoch` is bumped by `graph.mirror.reconcile` instead, which is the one
place every change to `graph_node` and `graph_edge` passes through. Anything
that does not bump it also did not change the tables, so the counter cannot
drift from what it describes. A writer added later gets this for free, because
it cannot maintain the mirror without going through the function that bumps.

## Fail closed

A segment built before this column existed records no source version, and such
a manifest is treated as NOT fresh rather than as matching. An unknown version
has to mean "rebuild", never "assume".
"""

from __future__ import annotations

from alembic import op

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE public.group_state "
        "ADD COLUMN IF NOT EXISTS graph_epoch bigint NOT NULL DEFAULT 0"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE public.group_state DROP COLUMN IF EXISTS graph_epoch")
