"""A changed value retires the one it replaces, when the relation says so.

Writing (Alice, employed_by, Acme) and then (Alice, employed_by, Globex) left
both live, because a fact's identity includes its target (#256). For a
relation declared single-valued the write now matches on (scope, source,
relation) and retires what it finds.

## The measurement

The issue asks for one fixture: one subject, one single-valued relation,
revised 0 to 4 times, in order and out of order, scored on whether the store's
current answer is the current value and nothing else.

    accuracy = 1.0 if the live values are exactly [the newest by valid time]
               0.0 otherwise

`test_the_baseline_keeps_every_value_live` records what the engine does with
no declaration, which is what it did before this existed: 1.0 at depth 0 and
0.0 at every depth after, since every value stays live. The declared runs
must be 1.0 at every depth, in every order tried. Both are asserted rather
than printed, so the numbers cannot drift from the code.

Out of order is the half that needs valid time. A store that let the last
ARRIVAL win would score 1.0 in order and fail every permutation whose newest
value did not arrive last.
"""

from __future__ import annotations

import itertools
import threading
import time

import numpy as np
import pytest
from hash_embedder import HashEmbedder

from echo_memory.graph import cardinality
from echo_memory.index import config as index_config
from echo_memory.index.build import build_scope
from echo_memory.index.reader import scoped_search
from echo_memory.infra.db import connect
from echo_memory.ingestion import write_episode as we
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval.query_memory import query_memory

GROUP = "g-single"
SUBJECT = "Alice"
RELATION = "employed_by"
EMPLOYERS = ["Acme", "Globex", "Initech", "Umbrella", "Hooli"]

#: Five instants a day apart, all comfortably in the past: `valid_from` in
#: the future is refused.
BASE = int(time.time()) - 30 * 86400
WHEN = [BASE + i * 86400 for i in range(len(EMPLOYERS))]


def _text(person: str, employer: str) -> str:
    return f"{person} works at {employer}"


def _employ(
    conn, employer, *, valid_from=None, person=SUBJECT, relation=RELATION,
    group=GROUP, session="s", text=None, confidence="extracted",
):
    fact = {
        "source": person, "target": employer, "relation_type": relation,
        "fact": text or _text(person, employer), "confidence": confidence,
    }
    if valid_from is not None:
        fact["valid_from"] = valid_from
    return write_episode(
        conn, group, session,
        [{"name": person, "type": "person"}, {"name": employer, "type": "company"}],
        [fact], None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )


def _declare(conn, relation=RELATION, group=GROUP, value="single"):
    return cardinality.declare(conn, group, relation, value, "claude-code")


def _live(conn, person=SUBJECT, relation=RELATION, group=GROUP) -> list[str]:
    """The employers the store currently says this person has."""
    rows = conn.execute(
        """SELECT t.name
             FROM public.graph_edge e
             JOIN public.graph_node s ON s.node_id = e.start_id
             JOIN public.graph_node t ON t.node_id = e.end_id
            WHERE e.group_id = %s AND s.name = %s AND e.relation_type = %s
              AND e.t_invalid IS NULL
            ORDER BY t.name""",
        (group, person, relation),
    ).fetchall()
    return [r[0] for r in rows]


def _accuracy(conn, expected: str) -> float:
    return 1.0 if _live(conn) == [expected] else 0.0


def _edge(conn, fact_id):
    return conn.execute(
        """SELECT fact, t_valid, t_invalid, t_created, t_expired
             FROM public.graph_edge WHERE edge_id = %s::bigint""",
        (fact_id,),
    ).fetchone()


def _audit(conn, kind, group=GROUP):
    return conn.execute(
        """SELECT affected_edge_ids::text[], before_fact, after_fact, summary
             FROM public.audit_entry
            WHERE group_id = %s AND mutation_type = %s
            ORDER BY id""",
        (group, kind),
    ).fetchall()


# The measurement.


@pytest.mark.parametrize("depth", range(5))
def test_the_baseline_keeps_every_value_live(migrated_db, depth):
    """No declaration, which is today's engine. Recorded first, as the issue
    asks: 1.0 with nothing to revise and 0.0 after the first revision."""
    conn = connect(migrated_db)

    for i in range(depth + 1):
        _employ(conn, EMPLOYERS[i], valid_from=WHEN[i], session=f"s{i}")

    assert _live(conn) == sorted(EMPLOYERS[: depth + 1])
    assert _accuracy(conn, EMPLOYERS[depth]) == (1.0 if depth == 0 else 0.0)


@pytest.mark.parametrize("depth", range(5))
def test_revised_in_order_leaves_the_newest_value_and_only_it(migrated_db, depth):
    conn = connect(migrated_db)
    _declare(conn)

    for i in range(depth + 1):
        _employ(conn, EMPLOYERS[i], valid_from=WHEN[i], session=f"s{i}")
        assert _accuracy(conn, EMPLOYERS[i]) == 1.0, (
            f"after revision {i}: live values are {_live(conn)}"
        )

    assert _accuracy(conn, EMPLOYERS[depth]) == 1.0


@pytest.mark.parametrize("depth", range(5))
def test_revised_in_order_without_valid_from(migrated_db, depth):
    """The common call: nobody backdates, every write carries `now`, and
    several land inside one second. Arrival order is then the only order
    there is, and the last write is the value."""
    conn = connect(migrated_db)
    _declare(conn)

    for i in range(depth + 1):
        _employ(conn, EMPLOYERS[i], session=f"s{i}")
        assert _accuracy(conn, EMPLOYERS[i]) == 1.0, (
            f"after revision {i}: live values are {_live(conn)}"
        )


def _orders(depth: int) -> list[tuple[int, ...]]:
    """Every arrival order but the sorted one, up to depth 3; at depth 4 the
    reversal, both rotations and two shuffles written out, because 119
    migrations of the schema would say nothing the others have not."""
    indexes = tuple(range(depth + 1))
    if depth < 4:
        return [o for o in itertools.permutations(indexes) if o != indexes]
    return [
        (4, 3, 2, 1, 0), (1, 2, 3, 4, 0), (4, 0, 1, 2, 3),
        (2, 4, 0, 3, 1), (3, 0, 4, 1, 2),
    ]


@pytest.mark.parametrize(
    "order",
    [order for depth in range(1, 5) for order in _orders(depth)],
    ids=lambda order: "".join(map(str, order)),
)
def test_revised_out_of_order_leaves_the_newest_value_and_only_it(migrated_db, order):
    """Checked after every write, not only the last. The value that must be
    live is the newest BY VALID TIME among those written so far, whatever
    order they arrived in."""
    conn = connect(migrated_db)
    _declare(conn)

    seen: list[int] = []
    for step, i in enumerate(order):
        result = _employ(conn, EMPLOYERS[i], valid_from=WHEN[i], session=f"s{step}")
        assert result["stored"], result
        seen.append(i)
        newest = EMPLOYERS[max(seen)]
        assert _accuracy(conn, newest) == 1.0, (
            f"order {order}, after writing {EMPLOYERS[i]}: live values are "
            f"{_live(conn)}, expected only {newest}"
        )

    stored = conn.execute(
        "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
    ).fetchone()[0]
    assert stored == len(order), "a value was lost rather than retired"


# What a cross-target retirement reports and records.


def test_the_response_names_the_value_it_retired(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    first = _employ(conn, "Acme")

    second = _employ(conn, "Globex", session="s2")

    assert first["superseded"] == []
    assert second["superseded"] == [{
        "fact_id": first["edges_created"][0],
        "replaced": "Alice works at Acme",
        "with": "Alice works at Globex",
        "cardinality": "single",
    }]
    assert second["stored"] is True
    assert len(second["edges_created"]) == 1


def test_a_cross_target_retirement_writes_an_audit_row_with_the_retired_text(
    migrated_db,
):
    """`t_invalid` is outside the attestation digest, so this row is the only
    record that the fact was retired, by what, and what it said."""
    conn = connect(migrated_db)
    _declare(conn)
    first = _employ(conn, "Acme")
    second = _employ(conn, "Globex", session="s2")

    (row,) = _audit(conn, "fact_superseded")

    assert row[0] == [first["edges_created"][0], second["edges_created"][0]]
    assert row[1] == "Alice works at Acme"
    assert row[2] == "Alice works at Globex"
    assert "single-valued" in row[3] and "'employed_by'" in row[3]


def test_the_retired_value_is_closed_in_both_times(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    first = _employ(conn, "Acme", valid_from=WHEN[0])

    _employ(conn, "Globex", valid_from=WHEN[1], session="s2")

    _fact, t_valid, t_invalid, _created, t_expired = _edge(conn, first["edges_created"][0])
    assert t_valid == WHEN[0]
    assert t_invalid == WHEN[1], "the old value stops being true when the new one starts"
    assert t_expired is not None and t_expired >= int(time.time()) - 60, (
        "a retirement that moved only the valid window leaves every known_at "
        "read returning the retired value as currently asserted"
    )


def test_an_as_of_read_still_returns_the_value_that_was_true_then(migrated_db):
    """Retired is not deleted. The point of closing a window rather than
    removing a row is that the past stays answerable."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme", valid_from=WHEN[0])
    _employ(conn, "Globex", valid_from=WHEN[2], session="s2")

    then = query_memory(
        conn, GROUP, None, 10, HashEmbedder(), about=[SUBJECT], as_of=WHEN[1]
    )
    today = query_memory(conn, GROUP, None, 10, HashEmbedder(), about=[SUBJECT])

    assert [f["fact"] for f in then["facts"]] == ["Alice works at Acme"]
    assert [f["fact"] for f in today["facts"]] == ["Alice works at Globex"]


def test_every_written_fact_is_attested_including_one_stored_closed(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    newer = _employ(conn, "Globex", valid_from=WHEN[2])
    older = _employ(conn, "Acme", valid_from=WHEN[0], session="s2")

    attested = {
        r[0] for r in conn.execute(
            "SELECT edge_id::text FROM public.fact_attestation WHERE group_id = %s",
            (GROUP,),
        ).fetchall()
    }

    assert set(newer["edges_created"] + older["edges_created"]) <= attested


# The backdated case.


def test_an_older_fact_does_not_retire_a_newer_one(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    newer = _employ(conn, "Globex", valid_from=WHEN[3])

    older = _employ(conn, "Acme", valid_from=WHEN[1], session="s2")

    assert _live(conn) == ["Globex"], "a backfilled older fact retired the current value"
    assert older["superseded"] == []
    assert older["stored"] is True
    (older_id,) = older["edges_created"]
    _fact, t_valid, t_invalid, t_created, t_expired = _edge(conn, older_id)
    assert t_valid == WHEN[1]
    assert t_invalid == WHEN[3], "it is closed where the newer value took over"
    assert t_expired == t_created, (
        "this store never asserted it as current, so its transaction window "
        "is empty; NULL here would put it in every known_at read"
    )
    assert older["backdated"] == [{
        "fact_id": older_id,
        "fact": "Alice works at Acme",
        "valid_until": WHEN[3],
        "current_fact_id": newer["edges_created"][0],
        "current": "Alice works at Globex",
    }]


def test_a_fact_stored_closed_answers_an_as_of_read_inside_its_window(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    _employ(conn, "Acme", valid_from=WHEN[1], session="s2")

    def at(moment):
        answer = query_memory(
            conn, GROUP, None, 10, HashEmbedder(), about=[SUBJECT], as_of=moment
        )
        return [f["fact"] for f in answer["facts"]]

    assert at(WHEN[2]) == ["Alice works at Acme"]
    assert at(WHEN[4]) == ["Alice works at Globex"]
    assert at(WHEN[0]) == []


def test_a_fact_stored_closed_is_in_no_known_at_read(migrated_db):
    """Two live values of a single-valued relation by another route, if it
    were: `known_at` alone asks what the store asserted, and it never
    asserted this one as current."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    _employ(conn, "Acme", valid_from=WHEN[1], session="s2")

    answer = query_memory(
        conn, GROUP, None, 10, HashEmbedder(), about=[SUBJECT],
        known_at=int(time.time()) + 5,
    )

    assert [f["fact"] for f in answer["facts"]] == ["Alice works at Globex"]


def test_a_fact_stored_closed_is_audited_as_such(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    older = _employ(conn, "Acme", valid_from=WHEN[1], session="s2")

    created = _audit(conn, "created")

    assert len(created) == 2
    assert created[1][0] == older["edges_created"]
    assert "created already closed" in created[1][3]
    assert "Alice works at Globex" in created[1][3]
    assert _audit(conn, "fact_superseded") == []


def test_resending_a_backdated_fact_is_a_restatement(migrated_db):
    """It is never live, so the ordinary restatement check cannot see it. A
    retry loop would otherwise store the same closed sentence once a try."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    first = _employ(conn, "Acme", valid_from=WHEN[1], session="s2")

    again = _employ(conn, "Acme", valid_from=WHEN[1], session="s3")

    assert again["edges_created"] == []
    assert again["restated"] == first["edges_created"]
    assert again["not_stored"] == "unchanged"
    stored = conn.execute(
        "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
    ).fetchone()[0]
    assert stored == 2


def test_the_same_sentence_with_another_valid_from_is_not_a_restatement(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    _employ(conn, "Acme", valid_from=WHEN[1], session="s2")

    other = _employ(conn, "Acme", valid_from=WHEN[0], session="s3")

    assert len(other["edges_created"]) == 1
    assert _live(conn) == ["Globex"]


def test_equal_valid_times_fall_back_to_arrival_order(migrated_db):
    """Valid time cannot order two values that share an instant, so the later
    write wins - which is what every write that does not backdate relies on."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme", valid_from=WHEN[2])

    _employ(conn, "Globex", valid_from=WHEN[2], session="s2")

    assert _live(conn) == ["Globex"]


# Restatement and the same-target rewrite keep the behaviour they had.


def test_an_exact_restatement_is_still_a_restatement(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    first = _employ(conn, "Acme")

    again = _employ(conn, "Acme", session="s2")

    assert again["edges_created"] == []
    assert again["superseded"] == []
    assert again["restated"] == first["edges_created"]
    assert again["not_stored"] == "unchanged"
    assert _audit(conn, "fact_superseded") == []


def test_rewriting_the_same_value_supersedes_as_it_always_did(migrated_db):
    """Same target, new text. That is the existing identity key matching, and
    it is reported exactly as an undeclared relation reports it."""
    conn = connect(migrated_db)
    _declare(conn)
    first = _employ(conn, "Acme")

    second = _employ(conn, "Acme", session="s2", text="Alice joined Acme as CTO")

    assert second["superseded"] == [{
        "fact_id": first["edges_created"][0],
        "replaced": "Alice works at Acme",
        "with": "Alice joined Acme as CTO",
    }]
    (row,) = _audit(conn, "fact_superseded")
    assert row[3] == (
        "invalidated 'Alice works at Acme', superseded by 'Alice joined Acme as CTO'"
    )
    assert _live(conn) == ["Acme"]


def test_two_values_in_one_episode_leave_the_last_one(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)

    result = write_episode(
        conn, GROUP, "s1",
        [{"name": SUBJECT, "type": "person"}, {"name": "Acme", "type": "company"},
         {"name": "Globex", "type": "company"}],
        [{"source": SUBJECT, "target": employer, "relation_type": RELATION,
          "fact": _text(SUBJECT, employer), "confidence": "extracted"}
         for employer in ("Acme", "Globex")],
        None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )

    assert len(result["edges_created"]) == 2
    assert _live(conn) == ["Globex"]


# What a declaration must not reach.


def test_an_undeclared_relation_behaves_as_it_did(migrated_db):
    conn = connect(migrated_db)
    _declare(conn, relation="lives_in")
    first = _employ(conn, "Acme")

    second = _employ(conn, "Globex", session="s2")

    assert _live(conn) == ["Acme", "Globex"]
    assert second["superseded"] == []
    assert "backdated" not in second
    assert sorted(second) == sorted(first), "the response gained or lost a key"
    assert _audit(conn, "fact_superseded") == []
    assert [r[3] for r in _audit(conn, "created")] == [
        "created: Alice works at Acme", "created: Alice works at Globex",
    ]


def test_an_older_fact_on_an_undeclared_relation_is_simply_live(migrated_db):
    conn = connect(migrated_db)
    _employ(conn, "Globex", valid_from=WHEN[3])

    older = _employ(conn, "Acme", valid_from=WHEN[1], session="s2")

    assert _live(conn) == ["Acme", "Globex"]
    assert "backdated" not in older


def test_a_relation_declared_multi_behaves_as_undeclared(migrated_db):
    conn = connect(migrated_db)
    _declare(conn, value="multi")
    _employ(conn, "Acme")

    second = _employ(conn, "Globex", session="s2")

    assert _live(conn) == ["Acme", "Globex"]
    assert second["superseded"] == []


def test_another_subjects_value_is_not_retired(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme", person="Bob")

    _employ(conn, "Globex", session="s2")

    assert _live(conn, person="Bob") == ["Acme"]
    assert _live(conn) == ["Globex"]


def test_many_subjects_may_share_one_value(migrated_db):
    """`single` is one value per SOURCE. It says nothing about the target:
    Acme may employ everybody."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme")

    second = _employ(conn, "Acme", person="Bob", session="s2")

    assert second["superseded"] == []
    assert _live(conn) == ["Acme"] and _live(conn, person="Bob") == ["Acme"]


def test_another_relation_on_the_same_subject_is_not_retired(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme", relation="invested_in")

    _employ(conn, "Globex", session="s2")

    assert _live(conn, relation="invested_in") == ["Acme"]


def test_a_declaration_in_one_scope_does_not_reach_another(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme", group="g-other")

    _employ(conn, "Globex", group="g-other", session="s2")

    assert _live(conn, group="g-other") == ["Acme", "Globex"]


def test_a_relation_written_in_both_directions_is_not_guarded(migrated_db):
    """The stated limit, pinned. `single` keys on the source, so a symmetric
    relation written from the other end is a different subject and retires
    nothing. Documented in graph/cardinality.py; this is what stops the
    documentation and the behaviour parting company."""
    conn = connect(migrated_db)
    _declare(conn, relation="married_to")
    _employ(conn, "Bob", relation="married_to")

    _employ(conn, SUBJECT, person="Carol", relation="married_to", session="s2")

    live = conn.execute(
        """SELECT count(*) FROM public.graph_edge
            WHERE group_id = %s AND relation_type = 'married_to'
              AND t_invalid IS NULL""",
        (GROUP,),
    ).fetchone()[0]
    assert live == 2


# More than one live value, which this code never writes and must still clear.


def test_every_live_value_is_retired_in_a_defined_order(migrated_db):
    """The unique index includes `end_id`, so nothing in the schema stops a
    subject holding several live values of a single-valued relation. A store
    can get there by a path this code does not own. One write must clear all
    of them, oldest first, not whichever a scan returned."""
    conn = connect(migrated_db)
    acme = _employ(conn, "Acme", valid_from=WHEN[1])["edges_created"][0]
    globex = _employ(conn, "Globex", valid_from=WHEN[0], session="s2")["edges_created"][0]
    # Declared underneath the conflict, which `declare` would refuse.
    conn.execute(
        """INSERT INTO public.relation_cardinality
               (group_id, relation_type, cardinality, declared_by)
           VALUES (%s, %s, 'single', 'test')""",
        (GROUP, RELATION),
    )

    third = _employ(conn, "Initech", valid_from=WHEN[2], session="s3")

    assert _live(conn) == ["Initech"]
    assert [s["fact_id"] for s in third["superseded"]] == [globex, acme], (
        "retired in (t_valid, edge id) order, not in insertion order"
    )
    assert [r[1] for r in _audit(conn, "fact_superseded")] == [
        "Alice works at Globex", "Alice works at Acme",
    ]


def test_a_fact_between_two_live_values_retires_only_the_older(migrated_db):
    conn = connect(migrated_db)
    acme = _employ(conn, "Acme", valid_from=WHEN[0])["edges_created"][0]
    _employ(conn, "Globex", valid_from=WHEN[3], session="s2")
    conn.execute(
        """INSERT INTO public.relation_cardinality
               (group_id, relation_type, cardinality, declared_by)
           VALUES (%s, %s, 'single', 'test')""",
        (GROUP, RELATION),
    )

    middle = _employ(conn, "Initech", valid_from=WHEN[1], session="s3")

    assert _live(conn) == ["Globex"]
    assert [s["fact_id"] for s in middle["superseded"]] == [acme]
    assert middle["backdated"][0]["valid_until"] == WHEN[3]


# Windows: no value vanishes, and no two overlap.


def _windows(conn):
    """employer -> (t_valid, t_invalid), for every fact about the subject."""
    rows = conn.execute(
        """SELECT t.name, e.t_valid, e.t_invalid
             FROM public.graph_edge e
             JOIN public.graph_node t ON t.node_id = e.end_id
            WHERE e.group_id = %s AND e.relation_type = %s
            ORDER BY e.edge_id""",
        (GROUP, RELATION),
    ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def _true_at(conn, moment):
    answer = query_memory(
        conn, GROUP, None, 10, HashEmbedder(), about=[SUBJECT], as_of=moment
    )
    return sorted(f["fact"].removeprefix("Alice works at ") for f in answer["facts"])


def test_a_value_replaced_within_the_second_does_not_vanish(migrated_db):
    """Two values of one single-valued relation in one episode carry the same
    `t_valid`, to the second. Closing the first at that instant gives it
    `t_invalid == t_valid`: live at no instant, so it is not retired, it is
    erased from every as-of read ever taken. Review finding."""
    conn = connect(migrated_db)
    _declare(conn)

    write_episode(
        conn, GROUP, "s1",
        [{"name": SUBJECT, "type": "person"}, {"name": "Acme", "type": "company"},
         {"name": "Globex", "type": "company"}],
        [{"source": SUBJECT, "target": employer, "relation_type": RELATION,
          "fact": _text(SUBJECT, employer), "confidence": "extracted"}
         for employer in ("Acme", "Globex")],
        None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )

    windows = _windows(conn)
    opened, closed = windows["Acme"]
    assert closed == opened + 1, (
        f"the first value's window is {opened}..{closed}; a window that "
        f"closes when it opens is invisible to every as-of read"
    )
    assert windows["Globex"] == (opened, None)
    assert "Acme" in _true_at(conn, opened), "the first value was never readable"
    assert _true_at(conn, opened + 1) == ["Globex"]
    assert _live(conn) == ["Globex"]


def test_two_writes_in_one_second_leave_the_first_a_window(migrated_db):
    """The same tie across two episodes, which is the common way to meet it
    and the reason refusing a second value in one episode would not have
    been enough."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme", valid_from=WHEN[2])

    _employ(conn, "Globex", valid_from=WHEN[2], session="s2")

    assert _windows(conn)["Acme"] == (WHEN[2], WHEN[2] + 1)
    assert _true_at(conn, WHEN[2] + 1) == ["Globex"]


def test_a_rival_that_does_not_tie_closes_exactly_when_its_replacement_starts(
    migrated_db,
):
    """The extra second is for a tie and for nothing else."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Acme", valid_from=WHEN[0])

    _employ(conn, "Globex", valid_from=WHEN[1], session="s2")

    assert _windows(conn)["Acme"] == (WHEN[0], WHEN[1])


def test_a_fact_arriving_in_the_middle_ends_the_closed_fact_before_it(migrated_db):
    """Globex from day 3, then Acme from day 1, then Initech from day 2.

    Acme is stored closed, day 1 to day 3. Initech is stored closed, day 2 to
    day 3. Left there, an as-of read on day 2 returns both Acme and Initech:
    two values of a single-valued relation, in the past, where nothing was
    looking. Review finding."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    acme = _employ(conn, "Acme", valid_from=WHEN[1], session="s2")
    assert _windows(conn)["Acme"] == (WHEN[1], WHEN[3]), "precondition"

    initech = _employ(conn, "Initech", valid_from=WHEN[2], session="s3")

    assert _windows(conn) == {
        "Globex": (WHEN[3], None),
        "Acme": (WHEN[1], WHEN[2]),
        "Initech": (WHEN[2], WHEN[3]),
    }
    assert _true_at(conn, WHEN[1] + 3600) == ["Acme"]
    assert _true_at(conn, WHEN[2] + 3600) == ["Initech"]
    assert _true_at(conn, WHEN[3] + 3600) == ["Globex"]
    assert _live(conn) == ["Globex"]
    # Already retired, so it is not reported as superseded a second time...
    assert initech["superseded"] == []
    # ...and the change to its window is on the record, with its text.
    (row,) = _audit(conn, "invalidated")
    assert row[0] == [acme["edges_created"][0], initech["edges_created"][0]]
    assert row[1] == "Alice works at Acme"
    assert "now ends when" in row[3]


def test_a_fact_arriving_before_a_closed_one_ends_where_that_one_starts(migrated_db):
    """The same three facts, told newest first. Acme must close at Initech's
    start on day 2, not at the live value's on day 3."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    _employ(conn, "Initech", valid_from=WHEN[2], session="s2")

    acme = _employ(conn, "Acme", valid_from=WHEN[1], session="s3")

    assert _windows(conn) == {
        "Globex": (WHEN[3], None),
        "Initech": (WHEN[2], WHEN[3]),
        "Acme": (WHEN[1], WHEN[2]),
    }
    assert acme["backdated"][0]["valid_until"] == WHEN[2]
    assert acme["backdated"][0]["current"] == "Alice works at Globex"
    assert _true_at(conn, WHEN[2] + 3600) == ["Initech"]
    assert _audit(conn, "invalidated") == []


@pytest.mark.parametrize(
    "order", list(itertools.permutations(range(4))),
    ids=lambda order: "".join(map(str, order)),
)
def test_history_never_overlaps_in_any_arrival_order(migrated_db, order):
    """Four values a day apart, in all 24 arrival orders. Whatever the order,
    the finished history is the same: each value true from its own day until
    the next one's, and exactly one value true at every instant."""
    conn = connect(migrated_db)
    _declare(conn)

    for step, i in enumerate(order):
        _employ(conn, EMPLOYERS[i], valid_from=WHEN[i], session=f"s{step}")

    assert _windows(conn) == {
        EMPLOYERS[i]: (WHEN[i], WHEN[i + 1] if i < 3 else None) for i in range(4)
    }
    for i in range(4):
        assert _true_at(conn, WHEN[i] + 3600) == [EMPLOYERS[i]]


def test_shortening_a_retired_window_discards_the_stale_segment(migrated_db):
    """A segment built while Acme's window ran to day 3 goes on saying so.
    The delta reconciles by what was created or expired since the build, and
    shortening an already retired fact's window is neither, so the segment
    is discarded and the read is answered from the store."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Globex", valid_from=WHEN[3])
    acme = _employ(conn, "Acme", valid_from=WHEN[1], session="s2")["edges_created"][0]
    root = index_config.root()
    build_scope(conn, root, GROUP)
    moment = WHEN[2] + 3600

    def served() -> set[str]:
        seen: set[str] = set()
        for i in range(20):
            q = np.asarray(HashEmbedder().embed(f"probe {i}"), dtype=np.float32)
            hits = scoped_search(
                conn, root, GROUP, q, 50, now=int(time.time()) + 1, as_of=moment
            )
            if hits is None:
                return set()
            seen |= {str(h.edge_id) for h in hits}
        return seen

    assert acme in served(), "precondition: the segment serves Acme on day 2"

    _employ(conn, "Initech", valid_from=WHEN[2], session="s3")

    assert acme not in served(), (
        "a segment built before the window was shortened still serves the "
        "fact inside the part of its window that no longer exists"
    )


# Two writers.


def test_two_writers_of_different_values_leave_exactly_one_live(
    migrated_db, monkeypatch
):
    """`graph_edge_active_uniq` includes `end_id`, so it cannot refuse this:
    two different employers are two different keys and both inserts are
    legal. Only the scope's write lock stands between two concurrent writers
    and two live values, each having looked and seen the same incumbent.

    ## Why this forces the interleaving rather than hoping for it

    The first version started two threads off a barrier and counted live
    rows. A reviewer replaced the advisory lock with a no-op and it passed
    five times out of five: two threads released together do not interleave
    inside a read-modify-write that takes a few milliseconds, so the test
    was measuring the scheduler.

    So the first writer is STOPPED between reading the live values and
    writing its own, and held there while the second writer is given every
    chance to run its whole episode. With the lock, the second writer cannot
    get past the transaction's first statement, the wait times out, and the
    first writer finishes alone. Without it, the second writer reads the same
    incumbent, retires it, commits, and the first writer then adds a second
    live value beside it.

    ## Why the write counter is stubbed

    `_increment_write_episode_count` upserts `group_state`, and as an early
    statement of the transaction its row lock serialises writers by accident;
    the comment at the advisory lock says so and says nothing records that
    the counter is load-bearing. Left in, this test would pass with the
    advisory lock deleted, pinned by a side effect of a counter. Stubbed, the
    advisory lock is the only thing under test.

    Verified by removing it: with `pg_advisory_xact_lock` replaced by
    `SELECT %s::text` this fails, on the first assertion below.
    """
    setup = connect(migrated_db)
    _declare(setup)
    # The subject and its incumbent exist first, so the race is over the
    # value and not over who creates the node.
    _employ(setup, "Acme", person=SUBJECT)

    monkeypatch.setattr(we, "_increment_write_episode_count", lambda conn, group_id: 1)

    read_done = threading.Event()
    second_finished = threading.Event()
    overtaken: list[bool] = []
    real_find = we._find_live_values

    def find_then_wait(conn, group_id, source_id, relation_type):
        values = real_find(conn, group_id, source_id, relation_type)
        if threading.current_thread().name == "first-writer":
            read_done.set()
            # Long enough for a whole unlocked episode, several times over.
            overtaken.append(second_finished.wait(timeout=3.0))
        return values

    monkeypatch.setattr(we, "_find_live_values", find_then_wait)

    errors: list[Exception] = []
    results: dict[str, dict] = {}

    def first() -> None:
        try:
            conn = connect(migrated_db)
            results["first"] = _employ(conn, "Globex", session="w1")
            conn.close()
        except Exception as e:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(e)

    def second() -> None:
        try:
            assert read_done.wait(timeout=10), "the first writer never read"
            conn = connect(migrated_db)
            results["second"] = _employ(conn, "Initech", session="w2")
            conn.close()
        except Exception as e:  # noqa: BLE001 - surfaced by the assertion below
            errors.append(e)
        finally:
            second_finished.set()

    threads = [
        threading.Thread(target=first, name="first-writer"),
        threading.Thread(target=second, name="second-writer"),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, f"writer raised: {errors}"
    assert overtaken == [False], (
        "the second writer ran its whole episode while the first was between "
        "reading the live values and writing its own: nothing serialised them"
    )
    assert all(r["stored"] for r in results.values()), results
    live = _live(setup)
    assert live == ["Initech"], (
        f"two concurrent writers left {live} live; the second to commit "
        f"should have retired the first's value"
    )
    assert [s["replaced"] for s in results["first"]["superseded"]] == [
        "Alice works at Acme"
    ]
    assert [s["replaced"] for s in results["second"]["superseded"]] == [
        "Alice works at Globex"
    ], "the second writer did not retire what the first one wrote"


def test_the_live_value_lookup_does_not_scan_the_table(migrated_db):
    """A plan, because a comment saying which index serves a query has been
    wrong in this codebase before."""
    conn = connect(migrated_db)
    _employ(conn, "Acme")
    start = conn.execute(
        "SELECT start_id::text FROM public.graph_edge WHERE group_id = %s LIMIT 1",
        (GROUP,),
    ).fetchone()[0]

    plan = "\n".join(
        r[0] for r in conn.execute(
            """EXPLAIN SELECT end_id::text, edge_id::text, fact, confidence,
                              causal_hint, t_valid
                 FROM public.graph_edge
                WHERE group_id = %s
                  AND start_id = %s::bigint
                  AND relation_type = %s
                  AND t_invalid IS NULL
                ORDER BY t_valid, edge_id""",
            (GROUP, start, RELATION),
        ).fetchall()
    )
    assert "Seq Scan" not in plan, f"the live value lookup scans the table:\n{plan}"
