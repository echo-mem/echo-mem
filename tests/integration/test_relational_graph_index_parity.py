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


#: Indexes the relational graph has that AGE never did, each with the
#: migration that added it. They are not in COVERED_BY because there is no
#: AGE counterpart to map, but they still have to be accounted for or the
#: totality check below would have a hole exactly their size.
RELATIONAL_ONLY = {
    "graph_node_pkey",            # 0039, the primary key
    "graph_edge_pkey",            # 0039, the primary key
    "graph_node_name_uniq",       # 0039, migration 0016's rule moved across
    "graph_node_aliases_idx",     # 0039, gin (aliases)
    "graph_edge_active_uniq",     # 0039, one live edge of a kind per pair
    "graph_edge_live_idx",        # 0040
    "graph_edge_start_idx",       # 0039
    "graph_edge_end_idx",         # 0039
    "graph_node_group_idx",       # 0039
    "graph_edge_group_idx",       # 0039
    # Found by this check on its first run, which is the point of it: both
    # were created by 0039 and neither was in any mapping, so nothing said
    # what they were for or whether a later migration could drop them.
    "graph_edge_hint_idx",        # 0039, partial on causal_hint for live edges
    "graph_edge_session_idx",     # 0039, on (provenance ->> 'session_id'),
                                  # which reattribute.py matches on
    "graph_edge_fact_fts_idx",    # 0039, the GIN index BM25 reads
    # 0049 added transaction time, which is a second pair of columns a read
    # can be bounded by. Valid time already had graph_edge_live_idx; these are
    # its counterparts, and a known_at read is a sequential scan without them.
    "graph_edge_tcreated_idx",    # 0049, (group_id, t_created)
    "graph_edge_texpired_idx",    # 0049, partial on t_expired for live rows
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


def test_every_graph_index_is_a_decided_one(migrated_db) -> None:
    """Totality, moved to the side that still exists.

    This read `pg_indexes WHERE schemaname = 'echo_memory'` and required
    every AGE index to have a decided counterpart. Migration 0046 drops that
    schema, so the set became empty and the assertion passed over nothing -
    which is worse than the three-assertions-that-three-indexes-exist shape
    this file was written to replace, because it still LOOKS like a totality
    check.

    So it runs the other way now: every index on `graph_node` and
    `graph_edge` must be one somebody decided on, either as an AGE
    counterpart or as a relational-only addition. An index dropped by a
    migration fails `test_every_counterpart_actually_exists`; an index added
    without a decision fails here.
    """
    decided = {v.removeprefix("prefix:") for v in COVERED_BY.values()} | RELATIONAL_ONLY
    with connect(migrated_db) as conn:
        present = {
            r[0]
            for r in conn.execute(
                """SELECT indexname FROM pg_indexes
                    WHERE schemaname = 'public'
                      AND tablename IN ('graph_node', 'graph_edge')"""
            ).fetchall()
        }
    assert present, "no indexes found on the graph tables; the scan is broken"
    undecided = sorted(present - decided)
    assert not undecided, (
        "these indexes on the graph tables are not in the mapping, so nobody "
        f"has said what they are for or whether they may be dropped: {undecided}. "
        "Add them to COVERED_BY if they replace an AGE index, or to "
        "RELATIONAL_ONLY with the migration that introduced them."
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
