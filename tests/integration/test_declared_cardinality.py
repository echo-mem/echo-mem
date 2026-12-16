"""Declaring that a relation holds one value at a time.

The declaration is what later lets a write retire the employer Alice no
longer has (#256). These tests are about the declaration alone: what it
accepts, what it refuses, and what a refusal tells the caller. What a write
then does with it is in test_single_valued_relations.py.

The refusals are most of this file, because a declaration is the one call in
this feature that changes what every later write retires, and each way of
getting it wrong has to cost nothing.
"""

from __future__ import annotations

import pytest
from hash_embedder import HashEmbedder

from echo_memory.eval.sweep import drop_scope
from echo_memory.graph import cardinality
from echo_memory.graph.cardinality import (
    CardinalityError,
    ConflictingDeclaration,
    LiveConflicts,
)
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "g-card"
OTHER = "g-card-other"


def _employ(conn, group, person, employer, session="s1"):
    result = write_episode(
        conn, group, session,
        [{"name": person, "type": "person"}, {"name": employer, "type": "company"}],
        [{"source": person, "target": employer, "relation_type": "employed_by",
          "fact": f"{person} works at {employer}", "confidence": "extracted"}],
        None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )
    assert result["stored"], result
    return result


def _rows(conn, group=GROUP):
    return conn.execute(
        """SELECT relation_type, cardinality, declared_by
             FROM public.relation_cardinality WHERE group_id = %s
            ORDER BY relation_type""",
        (group,),
    ).fetchall()


def test_a_declaration_is_recorded_with_who_made_it(migrated_db):
    conn = connect(migrated_db)

    result = cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    assert result["cardinality"] == "single"
    assert result["declared_by"] == "claude-code"
    assert result["unchanged"] is False
    assert _rows(conn) == [("employed_by", "single", "claude-code")]
    assert cardinality.single_relations(conn, GROUP) == {"employed_by"}


def test_an_undeclared_relation_is_not_single(migrated_db):
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    assert "knows" not in cardinality.single_relations(conn, GROUP)
    assert cardinality.single_relations(conn, OTHER) == frozenset(), (
        "a declaration leaked into another scope"
    )


def test_declaring_multi_explicitly_is_not_single(migrated_db):
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "knows", "multi", "claude-code")

    assert cardinality.single_relations(conn, GROUP) == frozenset()
    assert _rows(conn) == [("knows", "multi", "claude-code")]


def test_redeclaring_the_same_value_is_a_no_op(migrated_db):
    """And it keeps the first declarer. A repeat by another agent must not
    rewrite who decided."""
    conn = connect(migrated_db)
    first = cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    again = cardinality.declare(conn, GROUP, "employed_by", "single", "cursor")

    assert again["unchanged"] is True
    assert again["declared_by"] == "claude-code"
    assert again["declared_at"] == first["declared_at"]
    assert _rows(conn) == [("employed_by", "single", "claude-code")]


@pytest.mark.parametrize("first,second", [("single", "multi"), ("multi", "single")])
def test_a_conflicting_declaration_is_refused_and_names_the_existing_one(
    migrated_db, first, second
):
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", first, "claude-code")

    with pytest.raises(ConflictingDeclaration) as refused:
        cardinality.declare(conn, GROUP, "employed_by", second, "cursor")

    message = str(refused.value)
    assert f"already declared {first!r}" in message
    assert "'claude-code'" in message, "the refusal does not say who declared it"
    assert refused.value.existing["cardinality"] == first
    assert refused.value.existing["declared_at"] in message
    assert _rows(conn) == [("employed_by", first, "claude-code")], (
        "a refused declaration changed the one in force"
    )


def test_single_is_refused_over_conflicting_data_and_lists_it(migrated_db):
    conn = connect(migrated_db)
    _employ(conn, GROUP, "Alice", "Acme")
    _employ(conn, GROUP, "Alice", "Globex", session="s2")
    _employ(conn, GROUP, "Bob", "Acme", session="s3")

    with pytest.raises(LiveConflicts) as refused:
        cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    assert refused.value.n_subjects == 1, "Bob holds one value and is not a conflict"
    (conflict,) = refused.value.conflicts
    assert conflict["subject"] == "Alice"
    assert sorted(v["value"] for v in conflict["values"]) == ["Acme", "Globex"]
    assert sorted(v["fact"] for v in conflict["values"]) == [
        "Alice works at Acme", "Alice works at Globex",
    ]
    assert all(v["fact_id"] for v in conflict["values"])
    message = str(refused.value)
    assert "Alice (" in message and "Acme" in message and "Globex" in message
    assert "Nothing was declared" in message
    assert _rows(conn) == []


def test_a_refused_declaration_changes_no_fact(migrated_db):
    conn = connect(migrated_db)
    _employ(conn, GROUP, "Alice", "Acme")
    _employ(conn, GROUP, "Alice", "Globex", session="s2")

    with pytest.raises(LiveConflicts):
        cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    live = conn.execute(
        """SELECT count(*) FROM public.graph_edge
            WHERE group_id = %s AND t_invalid IS NULL""",
        (GROUP,),
    ).fetchone()[0]
    assert live == 2, "refusing the declaration retired a fact"


def test_conflicts_in_another_scope_do_not_refuse_this_one(migrated_db):
    conn = connect(migrated_db)
    _employ(conn, OTHER, "Alice", "Acme")
    _employ(conn, OTHER, "Alice", "Globex", session="s2")

    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    assert cardinality.single_relations(conn, GROUP) == {"employed_by"}


def test_conflicts_on_another_relation_do_not_refuse_this_one(migrated_db):
    conn = connect(migrated_db)
    _employ(conn, GROUP, "Alice", "Acme")
    _employ(conn, GROUP, "Alice", "Globex", session="s2")

    cardinality.declare(conn, GROUP, "lives_in", "single", "claude-code")

    assert cardinality.single_relations(conn, GROUP) == {"lives_in"}


def test_multi_is_accepted_over_data_that_holds_several_values(migrated_db):
    conn = connect(migrated_db)
    _employ(conn, GROUP, "Alice", "Acme")
    _employ(conn, GROUP, "Alice", "Globex", session="s2")

    cardinality.declare(conn, GROUP, "employed_by", "multi", "claude-code")

    assert _rows(conn) == [("employed_by", "multi", "claude-code")]


def test_the_listing_is_bounded_and_the_count_is_not(migrated_db):
    """Rows are placed directly: this is about the shape of a refusal over
    many subjects, and forty-four episodes through entity resolution would
    make it a test of resolution instead."""
    conn = connect(migrated_db)
    n = cardinality.MAX_CONFLICTS_LISTED + 2
    for i in range(n):
        base = 1000 + i * 10
        conn.execute(
            """INSERT INTO public.graph_node (node_id, group_id, name, type)
               VALUES (%s, %s, %s, 'person'), (%s, %s, %s, 'company'),
                      (%s, %s, %s, 'company')""",
            (base, GROUP, f"person-{i}", base + 1, GROUP, f"firm-a-{i}",
             base + 2, GROUP, f"firm-b-{i}"),
        )
        for offset in (1, 2):
            conn.execute(
                """INSERT INTO public.graph_edge
                       (edge_id, group_id, start_id, end_id, relation_type,
                        fact, confidence, t_valid, t_created, project, agent_id)
                   VALUES (%s, %s, %s, %s, 'employed_by', %s, 'extracted',
                           100, 100, 'p', 'claude-code')""",
                (base + offset, GROUP, base, base + offset, f"fact {i}.{offset}"),
            )

    with pytest.raises(LiveConflicts) as refused:
        cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    assert refused.value.n_subjects == n
    assert len(refused.value.conflicts) == cardinality.MAX_CONFLICTS_LISTED
    assert "and 2 more" in str(refused.value)


@pytest.mark.parametrize(
    "relation,value,by",
    [("employed_by", "one", "claude-code"), ("", "single", "claude-code"),
     ("   ", "single", "claude-code"), ("employed_by", "single", "")],
)
def test_a_malformed_declaration_is_refused(migrated_db, relation, value, by):
    conn = connect(migrated_db)

    with pytest.raises(CardinalityError):
        cardinality.declare(conn, GROUP, relation, value, by)

    assert _rows(conn) == []


def test_a_declaration_waits_for_the_scopes_write_lock(migrated_db):
    """Holding, not just calling. The check that no subject holds two values
    is a read followed by a write, and `write_episode` adds values under
    `episode|<group_id>`. A declaration that did not take the same lock could
    be made over data that stopped satisfying it a statement earlier."""
    import threading

    holder = connect(migrated_db)
    done = threading.Event()
    errors: list[Exception] = []

    def declare():
        try:
            conn = connect(migrated_db)
            cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
            conn.close()
        except Exception as e:  # noqa: BLE001 - surfaced below
            errors.append(e)
        finally:
            done.set()

    with holder.transaction():
        holder.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{GROUP}",)
        )
        thread = threading.Thread(target=declare)
        thread.start()
        assert not done.wait(timeout=1.0), (
            "the declaration finished while another transaction held the "
            "scope's write lock"
        )
    thread.join(timeout=30)

    assert done.is_set() and not errors, errors
    assert _rows(holder) == [("employed_by", "single", "claude-code")]


def test_drop_scope_takes_the_declarations_with_it(migrated_db):
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    cardinality.declare(conn, OTHER, "employed_by", "single", "claude-code")

    drop_scope(conn, GROUP)

    assert _rows(conn) == []
    assert _rows(conn, OTHER) == [("employed_by", "single", "claude-code")]


def test_a_whole_scope_erasure_takes_the_declarations_and_a_fact_one_does_not(
    migrated_db,
):
    from echo_memory import erasure

    conn = connect(migrated_db)
    created = _employ(conn, GROUP, "Alice", "Acme")
    _employ(conn, GROUP, "Bob", "Globex", session="s2")
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    erasure.erase(
        conn, GROUP, erasure.plan(conn, GROUP, fact=created["edges_created"][0]),
        requested_by="test",
    )
    assert _rows(conn) == [("employed_by", "single", "claude-code")], (
        "erasing one fact removed a declaration that still governs the rest"
    )

    erasure.erase(
        conn, GROUP, erasure.plan(conn, GROUP, scope=True), requested_by="test"
    )
    assert _rows(conn) == []
