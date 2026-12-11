"""index the two columns a stale-read reconciliation asks about

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-03

Echo Index reads reconcile a segment against everything written since it was
built. Profiled per query against a 1,082-fact scope, that reconciliation cost
1.461 ms - an additions query at 1.164 and a suppressions query at 0.297 -
against arithmetic of 0.023 ms. Fifty-nine percent of the read, and more than
sixty times the thing the index exists to accelerate. The replacement was
exact and not faster, and this is why.

Both queries filter on a fact's bitemporal columns, which live inside the
`properties` agtype and had no index. So each one joined `fact_embedding` to
every fact in the scope and evaluated the predicate per row.

Measured on the author's store, same queries, before and after:

    additions     1.164 ms  ->  0.078 ms   (15x)
    suppressions  0.297 ms  ->  0.027 ms   (11x)

Both plans become a Bitmap Index Scan. The delta falls from 1.461 ms to
0.105 ms.

## Why this and not a change counter

The first attempt was a `scope_version` table bumped by an AFTER trigger on
the fact table, so a read could skip the delta entirely with one primary key
lookup when nothing had changed. A trigger was chosen deliberately over an
application counter, because `write_episode`, `merge`, `erasure` and the
bundle importer all modify facts and only one of them would have been
remembered - and a fast path keyed on an incomplete signal serves erased facts
for the life of the segment.

**It does not work, and the reason is worth recording.** Apache AGE's Cypher
writes do not fire PostgreSQL row-level triggers. Verified directly: in one
session, against one table, a `cypher(... CREATE ...)` left the counter
untouched while a plain `INSERT` incremented it. AGE builds its tuples through
its own executor path and never invokes the standard trigger machinery.

That is the third thing AGE was chosen for that it does not do, after
index-free adjacency and arbitrary-depth traversal. It also means no
trigger-based invariant over this graph can be trusted while writes go through
Cypher, which is a constraint worth knowing before somebody reaches for one
again.

The counter can come back, and will work, once writes land in the relational
`graph_edge` table migration 0039 created. Until then the honest move is to
make the question cheap rather than to skip it on a signal that is wrong.

## The casts are indexable, which is not obvious

`properties ->> 'key'` is `agtype_access_operator`, which is IMMUTABLE -
migration 0016 relies on the same property for the one-node-per-name index.
The `::bigint` cast on its result is immutable too, so the whole expression
can be indexed. This was tested before being written rather than assumed.

The suppressions index is partial on `t_invalid IS NOT NULL`, because a
suppression is by definition a fact that has one, and the overwhelming
majority of rows in a healthy store do not. Supersession never deletes, so the
unfiltered index would grow with the store while the useful part of it did
not.
"""

from alembic import op

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ag_catalog on the path for the agtype operator in the index expression.
    # A migration that assumes the session already has it is how 0028 broke a
    # live upgrade: alembic opens its own connection and inherits nothing.
    op.execute('SET search_path = ag_catalog, "$user", public')

    # Additions: facts written since a segment's watermark. Scoped first,
    # because every read is inside one group and a global index on t_valid
    # would make the planner walk other tenants' rows to answer.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS fact_group_tvalid_idx
            ON echo_memory."FACT" (
                (properties ->> '"group_id"'::agtype),
                ((properties ->> '"t_valid"'::agtype)::bigint)
            )
        """
    )

    # Suppressions: facts the segment believes are live and that have since
    # been retired. Partial, because a row without t_invalid can never be one.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS fact_group_tinvalid_idx
            ON echo_memory."FACT" (
                (properties ->> '"group_id"'::agtype),
                ((properties ->> '"t_invalid"'::agtype)::bigint)
            )
            WHERE (properties ->> '"t_invalid"'::agtype) IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS echo_memory.fact_group_tinvalid_idx")
    op.execute("DROP INDEX IF EXISTS echo_memory.fact_group_tvalid_idx")
