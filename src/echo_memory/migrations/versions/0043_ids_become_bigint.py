"""the eight columns that point at a fact stop being graphid

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-07

Eight columns across seven tables hold an AGE `graphid`:

    audit_entry.affected_edge_ids   graphid[]
    audit_entry.affected_node_id    graphid
    causal_hint_scan.edge_id        graphid
    fact_attestation.edge_id        graphid
    fact_embedding.edge_id          graphid
    fact_evidence.edge_id           graphid
    fact_verification.edge_id       graphid
    node_embedding.node_id          graphid

`graphid` is an int64 underneath - 16 bits of label id and 48 bits of
sequence - and `::text::bigint` round-trips it exactly, which is the property
migration 0039 already relies on to give `graph_node` and `graph_edge` the
same ids AGE assigned. So **every value here is unchanged**. Only the type
moves.

That matters more than it sounds. `fact_id` is public API: customers hold
them, `echo-memory why` takes one, and `audit_entry.affected_edge_ids` and
`read_event.returned_fact_ids` are history nobody may rewrite. A migration
that renumbered would invalidate all of it. This one cannot, because the
integer is carried across rather than regenerated.

Attestation is likewise unaffected. `claims_of` feeds `canonical()` feeds
`digest()`, and every input is a value rather than a type - `str(edge_id)`
produces the same digits from a bigint as from a graphid - so an existing
chain still verifies without re-attesting anything.

## Why this comes before the Cypher rewrite

The readers that still join AGE to one of these columns need one explicit
cast each while both type systems coexist, and the readers that have already
moved to `graph_edge` need none at all. Doing the rewrite first would have
meant adding a cast to every reader and removing it one change later - two
edits each, and the second is the kind nobody finishes.

The failure is at least loud rather than silent. Measured directly:

    SELECT '844424930131969'::graphid = 844424930131969::bigint;
    ERROR:  operator does not exist: graphid = bigint

so a missed cast stops the query. That is NOT true on the Python side, where
comparing a graphid rendered as a string against an int is silently false for
every row, and has already turned a targeted delete into a full one once.

## What this does not do

It does not drop the AGE extension, and it does not stop anything writing to
AGE. The label tables still hold `id`, `start_id` and `end_id` as `graphid`,
because those are AGE's own columns and they go when the extension does.
"""

from __future__ import annotations

from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None

#: table, column. Scalar columns only; the array is handled separately.
_SCALAR: tuple[tuple[str, str], ...] = (
    ("audit_entry", "affected_node_id"),
    ("causal_hint_scan", "edge_id"),
    ("fact_attestation", "edge_id"),
    ("fact_embedding", "edge_id"),
    ("fact_evidence", "edge_id"),
    ("fact_verification", "edge_id"),
    ("node_embedding", "node_id"),
)


def upgrade() -> None:
    # ag_catalog on the path for the graphid casts below, set by this
    # migration rather than inherited: a migration that relies on a previous
    # session's search_path has shipped broken from this repository twice.
    op.execute('SET search_path = ag_catalog, "$user", public')

    for table, column in _SCALAR:
        op.execute(
            f"ALTER TABLE public.{table} "
            f"ALTER COLUMN {column} TYPE bigint USING {column}::text::bigint"
        )

    # The array casts element-wise, which keeps its ORDER. That is not a
    # detail: `affected_edge_ids` is read positionally - a supersession
    # records [old, new] and the pair is meaningful - so a conversion that
    # reordered would silently rewrite history rather than retype it.
    #
    # The obvious shape, unnesting WITH ORDINALITY and re-aggregating, is
    # rejected: `ALTER COLUMN ... TYPE ... USING` refuses a subquery with
    # "cannot use subquery in transform expression". A chained array cast
    # needs no subquery and preserves order and NULLs by construction.
    op.execute(
        "ALTER TABLE public.audit_entry "
        "ALTER COLUMN affected_edge_ids TYPE bigint[] "
        "USING affected_edge_ids::text[]::bigint[]"
    )


def downgrade() -> None:
    op.execute('SET search_path = ag_catalog, "$user", public')
    op.execute(
        "ALTER TABLE public.audit_entry "
        "ALTER COLUMN affected_edge_ids TYPE ag_catalog.graphid[] "
        "USING affected_edge_ids::text[]::ag_catalog.graphid[]"
    )
    for table, column in reversed(_SCALAR):
        op.execute(
            f"ALTER TABLE public.{table} "
            f"ALTER COLUMN {column} TYPE ag_catalog.graphid "
            f"USING {column}::text::ag_catalog.graphid"
        )
