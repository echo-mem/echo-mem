"""Every index AGE carries must have a counterpart on 0039's tables.

The relational graph exists because the planner can reach it. Shipping it
with a thinner index set than the thing it replaces gives that argument away,
and does so silently: a plan that changes from an index scan to a sequential
one is not an error, no test asserts a plan, and the symptom is latency
nobody attributes.

This project has already met that failure from the other side. `claims_of`
planned as a sequential scan through Cypher at 3.75 ms and as an index-only
scan against a table at 0.026 ms, and nothing reported a problem for as long
as it was merely slow.

So this is not three assertions that three indexes exist - that guard would
pass while a fourth went missing. It is a mapping from every AGE index to
the relational index that covers it, and an assertion that the mapping is
TOTAL. Add an index to the AGE side without deciding what covers it, and
this fails naming the one you left out.
"""

from __future__ import annotations

from echo_memory.infra.db import connect

# AGE index -> how the relational graph answers the same lookup.
#
# "prefix:<index>" means a wider index leads with the same column, so the
# lookup uses it as a prefix. That is a wider read per row, not a missing
# index, and 0041 records why a narrower duplicate was not added on a guess.
COVERED_BY = {
    "fact_group_project_idx": "graph_edge_project_idx",
    "fact_group_agent_idx": "graph_edge_agent_idx",
    "fact_group_start_idx": "graph_edge_start_idx",
    "fact_group_end_idx": "graph_edge_end_idx",
    "fact_group_validity_idx": "graph_edge_live_idx",
    "fact_text_idx": "graph_edge_fact_fts_idx",
    "fact_active_group_idx": "graph_edge_live_idx",
    "fact_active_id_idx": "prefix:graph_edge_start_idx",
    "fact_group_idx": "prefix:graph_edge_start_idx",
    "node_name_per_group_idx": "graph_node_name_uniq",
    "node_group_idx": "prefix:graph_node_name_uniq",
    "node_id_idx": "graph_node_pkey",
    # Added by 0044 so the mirror could look a fact up by id without scanning
    # every fact in the deployment. The mirror is gone - the writers write
    # these tables directly - and so is the need for it, but it is still the
    # index AGE lacked and `graph_edge_pkey` is still the counterpart. It is
    # dropped in the same migration as the extension.
    "fact_id_idx": "graph_edge_pkey",
    # Migration 0040's two bitemporal indexes. `graph_edge_live_idx` does NOT
    # cover these: it is partial on `t_invalid IS NULL`, and the delta asks
    # about facts written since a watermark whether or not they have since
    # been superseded, which is precisely the rows the partial index excludes.
    "fact_group_tvalid_idx": "graph_edge_tvalid_idx",
    "fact_group_tinvalid_idx": "graph_edge_tinvalid_idx",
    # One partial index per reserved node type, as 0034 creates them.
    "node_decision_group_idx": "graph_node_decision_idx",
    "node_action_group_idx": "graph_node_action_idx",
    "node_outcome_group_idx": "graph_node_outcome_idx",
}


def _indexes(conn, schema: str) -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = %s", (schema,)
        ).fetchall()
    }


# Each test opens and closes its own connection rather than taking one from a
# fixture. A connection that outlives the test races `migrated_db`'s teardown,
# which downgrades to base: the downgrade half-applies, and every later test in
# the session then fails inside its own migration, looking like a bug in
# whatever happened to run next. That cost an hour to trace the first time.


def test_every_age_index_has_a_decided_counterpart(migrated_db) -> None:
    with connect(migrated_db) as conn:
        age = _indexes(conn, "echo_memory")
    # AGE creates its own internal indexes on the label tables; only the ones
    # this project added are ours to match, and those all carry our names.
    ours = {n for n in age if n in COVERED_BY or n.endswith(("_idx", "_uniq"))}
    undecided = sorted(n for n in ours if n not in COVERED_BY)
    assert not undecided, (
        "these AGE indexes have no decided counterpart on graph_node/graph_edge, so the "
        f"cutover would turn each into a sequential scan: {undecided}. Add the index in a "
        "migration and map it here, or map it to 'prefix:<index>' and say why in the migration."
    )


def test_every_counterpart_actually_exists(migrated_db) -> None:
    with connect(migrated_db) as conn:
        public = _indexes(conn, "public")
    wanted = {v.removeprefix("prefix:") for v in COVERED_BY.values()}
    missing = sorted(w for w in wanted if w not in public)
    assert not missing, (
        f"the mapping names relational indexes that do not exist: {missing}. "
        "A mapping that points at nothing passes nothing."
    )


def test_the_0041_indexes_are_present(migrated_db) -> None:
    """Named explicitly, because these are the ones the audit found missing."""
    with connect(migrated_db) as conn:
        public = _indexes(conn, "public")
    for name in (
        "graph_edge_tvalid_idx",
        "graph_edge_tinvalid_idx",
        "graph_edge_project_idx",
        "graph_edge_agent_idx",
        "graph_node_decision_idx",
        "graph_node_action_idx",
        "graph_node_outcome_idx",
    ):
        assert name in public, f"{name} is missing; migration 0041 did not apply"
