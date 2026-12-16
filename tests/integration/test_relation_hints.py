"""A write that puts a new relation name on a known subject says which names
that subject already carries (#301).

Supersession keys on the relation name, and #298 measured agents reusing a
name for the same slot 0.190 of the time. These tests pin when the hint
appears, when it must not, and that it can never cost the write.
"""

from __future__ import annotations

from hash_embedder import HashEmbedder

from echo_memory.infra.db import connect
from echo_memory.ingestion import relation_hint
from echo_memory.ingestion.write_episode import write_episode

GROUP = "g-hint"


def _write(conn, facts, group=GROUP, session="s1", new=()):
    names = {}
    for f in facts:
        names[f["source"]] = None
        names[f["target"]] = None
    result = write_episode(
        conn, group, session,
        [{"name": n, "type": "thing"} for n in names],
        [
            {"confidence": "extracted", "fact": f"{f['source']} {f['relation_type']} {f['target']}", **f}
            for f in facts
        ],
        {n: {"resolved_to": "new"} for n in new} or None,
        HashEmbedder(), assume_new=False, agent_id="claude-code",
    )
    assert result["stored"], result
    return result


def _fact(source, relation, target):
    return {"source": source, "target": target, "relation_type": relation}


def test_a_new_name_on_a_known_subject_lists_the_names_it_already_has(migrated_db):
    conn = connect(migrated_db)
    _write(conn, [_fact("Alice", "employed_by", "Acme")])

    result = _write(conn, [_fact("Alice", "works_at", "Globex")], session="s2")

    hints = result["relation_hints"]
    assert hints["note"] == relation_hint.GUIDANCE
    assert hints["subjects"] == [{
        "subject": "Alice",
        "relation_type": "works_at",
        "existing": [{"relation_type": "employed_by", "facts": 1}],
        "existing_count": 1,
    }]


def test_a_first_fact_on_a_subject_has_nothing_to_hint(migrated_db):
    conn = connect(migrated_db)

    result = _write(conn, [_fact("Alice", "employed_by", "Acme")])

    assert "relation_hints" not in result


def test_reusing_a_name_the_subject_already_carries_is_silent(migrated_db):
    """The consistent writer, which is the one this exists to produce, must
    never see it."""
    conn = connect(migrated_db)
    _write(conn, [_fact("Alice", "employed_by", "Acme"), _fact("Alice", "lives_in", "Paris")])

    result = _write(conn, [_fact("Alice", "employed_by", "Globex")], session="s2")

    assert "relation_hints" not in result


def test_facts_written_together_do_not_hint_at_each_other(migrated_db):
    conn = connect(migrated_db)

    result = _write(conn, [_fact("Alice", "employed_by", "Acme"), _fact("Alice", "lives_in", "Paris")])

    assert "relation_hints" not in result


def test_a_name_whose_facts_are_all_retired_still_counts_as_known(migrated_db):
    """A name used and later superseded is still the subject's name for that
    slot, so writing it again is reuse, not a new name."""
    conn = connect(migrated_db)
    _write(conn, [_fact("Alice", "employed_by", "Acme"), _fact("Alice", "lives_in", "Paris")])
    conn.execute(
        "UPDATE public.graph_edge SET t_invalid = t_valid + 1 "
        "WHERE group_id = %s AND relation_type = 'employed_by'",
        (GROUP,),
    )

    result = _write(conn, [_fact("Alice", "employed_by", "Globex")], session="s2")

    assert "relation_hints" not in result


def test_only_live_names_are_listed(migrated_db):
    conn = connect(migrated_db)
    _write(conn, [_fact("Alice", "employed_by", "Acme"), _fact("Alice", "lives_in", "Paris")])
    conn.execute(
        "UPDATE public.graph_edge SET t_invalid = t_valid + 1 "
        "WHERE group_id = %s AND relation_type = 'lives_in'",
        (GROUP,),
    )

    result = _write(conn, [_fact("Alice", "works_at", "Globex")], session="s2")

    listed = [e["relation_type"] for e in result["relation_hints"]["subjects"][0]["existing"]]
    assert listed == ["employed_by"]


def test_names_are_listed_most_recent_first_and_capped_with_the_full_count(migrated_db):
    conn = connect(migrated_db)
    relations = [f"r{i}" for i in range(relation_hint.MAX_NAMES + 2)]
    for i, rel in enumerate(relations):
        _write(conn, [_fact("Alice", rel, f"T{i}")], session=f"s{i}", new=[f"T{i}"])
        # t_created is whole seconds; spread them so "most recent" is not a tie.
        conn.execute(
            "UPDATE public.graph_edge SET t_created = %s "
            "WHERE group_id = %s AND relation_type = %s",
            (1_000 + i, GROUP, rel),
        )

    result = _write(conn, [_fact("Alice", "new_name", "Z")], session="last")

    hint = result["relation_hints"]["subjects"][0]
    assert [e["relation_type"] for e in hint["existing"]] == list(reversed(relations))[: relation_hint.MAX_NAMES]
    assert hint["existing_count"] == len(relations)


def test_ties_on_time_are_broken_by_name(migrated_db):
    conn = connect(migrated_db)
    _write(conn, [_fact("Alice", "b_rel", "X"), _fact("Alice", "a_rel", "Y")])
    conn.execute("UPDATE public.graph_edge SET t_created = 5 WHERE group_id = %s", (GROUP,))

    result = _write(conn, [_fact("Alice", "c_rel", "Z")], session="s2")

    listed = [e["relation_type"] for e in result["relation_hints"]["subjects"][0]["existing"]]
    assert listed == ["a_rel", "b_rel"]


def test_only_the_subject_end_is_read(migrated_db):
    """`single` keys on the source, so a name new to a fact's target is not
    a name that could have superseded anything."""
    conn = connect(migrated_db)
    _write(conn, [_fact("Alice", "employed_by", "Acme")])

    result = _write(conn, [_fact("Acme", "located_in", "Paris")], session="s2")

    assert "relation_hints" not in result


def test_hints_per_episode_are_capped(migrated_db):
    conn = connect(migrated_db)
    n = relation_hint.MAX_HINTS + 2
    _write(conn, [_fact(f"P{i}", "employed_by", f"C{i}") for i in range(n)])

    result = _write(conn, [_fact(f"P{i}", "works_at", f"D{i}") for i in range(n)], session="s2")

    subjects = [h["subject"] for h in result["relation_hints"]["subjects"]]
    assert subjects == [f"P{i}" for i in range(relation_hint.MAX_HINTS)]


def test_a_failure_producing_hints_never_costs_the_write(migrated_db, monkeypatch):
    conn = connect(migrated_db)
    _write(conn, [_fact("Alice", "employed_by", "Acme")])

    def boom(*_args, **_kwargs):
        raise RuntimeError("hint failed")

    monkeypatch.setattr(relation_hint, "relation_hints", boom)
    result = _write(conn, [_fact("Alice", "works_at", "Globex")], session="s2")

    assert result["stored"] is True
    assert len(result["edges_created"]) == 1
    assert "relation_hints" not in result
