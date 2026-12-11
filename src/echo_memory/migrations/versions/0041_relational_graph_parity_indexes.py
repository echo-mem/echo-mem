"""the indexes AGE carries that 0039's tables did not

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-06

0039 created `graph_node` and `graph_edge` and gave them nine indexes. An
audit against what the AGE label tables actually carry found seven more with
no counterpart, and the cutover would have turned each of them from an index
scan into a sequential one - silently, because a plan change is not an error,
no test asserts a plan, and the symptom is latency nobody attributes.

This project has met that failure from the other side. `claims_of` planned as
a sequential scan through Cypher at 3.75 ms and as an index-only scan against
a table at 0.026 ms, and nothing reported a problem for as long as it was
merely slow. The whole argument for 0039's tables is that the planner can
reach them; shipping them with a thinner index set than the thing they
replace gives that argument away.

Two of the seven matter more than the rest. `fact_group_tvalid_idx` and
`fact_group_tinvalid_idx` are migration 0040, which exists because those two
columns were unindexed and the Echo Index delta reconciliation therefore cost
1.461 ms against arithmetic of 0.023 - fifty-nine percent of the read, and
more than sixty times the thing the index exists to accelerate. Leaving them
off the relational side would have reintroduced exactly that regression one
migration after measuring it away.

Note that `graph_edge_live_idx (group_id, t_valid DESC) WHERE t_invalid IS
NULL` does NOT cover them. It is partial, and the delta asks about facts
written since a watermark whether or not they have since been superseded, so
the partial index excludes precisely the rows the reconciliation exists to
find.

The node type indexes mirror 0034's shape: one partial index per reserved
type, with the list imported rather than written out, for the reason 0034
gives - a type added to the vocabulary and not to the schema is a reader that
silently starts scanning.

What is deliberately NOT added:

`fact_group_idx (group_id)` over every version, and `node_group_idx
(group_id)`, have no exact counterpart, but `graph_edge_start_idx (group_id,
start_id)` and `graph_node_name_uniq (group_id, lower(name))` lead with the
same column, so those lookups use them as a prefix. That is a wider index
than needed - more bytes per matching row - not a missing one. A narrower
duplicate costs a write on every insert to save a fraction of a read, and
nothing here has measured that trade, so it stays unadded rather than added
on a guess.

`tests/integration/test_relational_graph_index_parity.py` holds the mapping
from each AGE index to what covers it, and fails if an index is added to the
AGE side without a decision recorded for the relational one.
"""

from __future__ import annotations

from alembic import op

from echo_memory.intelligence import vocabulary

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The delta reconciliation's two columns. See 0040 for the measurement.
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_tvalid_idx "
        "ON public.graph_edge (group_id, t_valid)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_tinvalid_idx "
        "ON public.graph_edge (group_id, t_invalid)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_project_idx "
        "ON public.graph_edge (group_id, project)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_agent_idx "
        "ON public.graph_edge (group_id, agent_id)"
    )
    for node_type in sorted(vocabulary.RESERVED_NODE_TYPES):
        op.execute(
            f"CREATE INDEX IF NOT EXISTS graph_node_{node_type}_idx "
            f"ON public.graph_node (group_id) WHERE type = '{node_type}'"
        )


def downgrade() -> None:
    for node_type in sorted(vocabulary.RESERVED_NODE_TYPES):
        op.execute(f"DROP INDEX IF EXISTS public.graph_node_{node_type}_idx")
    op.execute("DROP INDEX IF EXISTS public.graph_edge_agent_idx")
    op.execute("DROP INDEX IF EXISTS public.graph_edge_project_idx")
    op.execute("DROP INDEX IF EXISTS public.graph_edge_tinvalid_idx")
    op.execute("DROP INDEX IF EXISTS public.graph_edge_tvalid_idx")
