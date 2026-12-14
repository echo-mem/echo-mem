"""`include_superseded`: the values a single-valued relation used to hold.

A current-time read of a single-valued relation returns the current value and
nothing else, which is the point of retiring the others (#256). A caller that
wants to say "Globex, and Acme before that until March" has the answer in the
store and no way to ask for it short of guessing an `as_of`.

So a read can ask. Off by default, and then the answer is what it always was.
On, each returned fact of a single-valued relation carries the facts it
replaced, each labelled with the instant it was retired.

It is product code and not a benchmark adapter's, because the HaluMem adapter
(#259) needs exactly this and a number measured through code a customer cannot
call is not a number about the product.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from hash_embedder import HashEmbedder

from echo_memory.graph import cardinality
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval import query_memory as qm
from echo_memory.retrieval.query_memory import query_memory

GROUP = "g-history"
BASE = int(time.time()) - 30 * 86400
WHEN = [BASE + i * 86400 for i in range(5)]


def _employ(conn, employer, valid_from, *, person="Alice", relation="employed_by",
            session="s"):
    result = write_episode(
        conn, GROUP, session,
        [{"name": person, "type": "person"}, {"name": employer, "type": "company"}],
        [{"source": person, "target": employer, "relation_type": relation,
          "fact": f"{person} works at {employer}", "confidence": "extracted",
          "valid_from": valid_from}],
        None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )
    assert result["stored"], result
    return result["edges_created"][0]


def _about(conn, person="Alice", **kwargs):
    return query_memory(conn, GROUP, None, 10, HashEmbedder(), about=[person], **kwargs)


def _history(conn):
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    return [
        _employ(conn, employer, WHEN[i], session=f"s{i}")
        for i, employer in enumerate(["Acme", "Globex", "Initech"])
    ]


def test_the_default_answer_carries_no_history(migrated_db):
    conn = connect(migrated_db)
    _history(conn)

    answer = _about(conn)

    assert [f["fact"] for f in answer["facts"]] == ["Alice works at Initech"]
    assert "superseded" not in answer["facts"][0]


def test_false_is_the_default(migrated_db):
    conn = connect(migrated_db)
    _history(conn)

    assert _about(conn) == _about(conn, include_superseded=False)


def test_retired_values_come_back_labelled_with_when_they_were_retired(migrated_db):
    conn = connect(migrated_db)
    acme, globex, initech = _history(conn)

    answer = _about(conn, include_superseded=True)

    (fact,) = answer["facts"]
    assert fact["fact_id"] == initech
    assert fact["superseded"] == [
        {
            "fact_id": globex, "fact": "Alice works at Globex", "value": "Globex",
            "valid_from": WHEN[1], "retired_at": WHEN[2],
            "retired_on": datetime.fromtimestamp(WHEN[2], tz=UTC)
            .date().isoformat(),
        },
        {
            "fact_id": acme, "fact": "Alice works at Acme", "value": "Acme",
            "valid_from": WHEN[0], "retired_at": WHEN[1],
            "retired_on": datetime.fromtimestamp(WHEN[1], tz=UTC)
            .date().isoformat(),
        },
    ], "newest retirement first, each with the instant it stopped being true"


def test_the_live_answer_is_the_same_with_and_without_history(migrated_db):
    """History rides on the fact that replaced it. It is not a candidate and
    takes no slot: asking for it must not change which facts are returned."""
    conn = connect(migrated_db)
    _history(conn)
    _employ(conn, "Hooli", WHEN[0], person="Bob", session="b")

    plain = query_memory(conn, GROUP, "who works where", 1, HashEmbedder())
    full = query_memory(
        conn, GROUP, "who works where", 1, HashEmbedder(), include_superseded=True
    )

    assert [f["fact_id"] for f in full["facts"]] == [f["fact_id"] for f in plain["facts"]]
    assert len(full["facts"]) == 1, "retired values took a slot in top_k"


def test_a_ranked_read_carries_history_too(migrated_db):
    conn = connect(migrated_db)
    _history(conn)

    answer = query_memory(
        conn, GROUP, "Alice works at Initech", 5, HashEmbedder(),
        include_superseded=True,
    )

    current = next(f for f in answer["facts"] if f["fact"] == "Alice works at Initech")
    assert [s["value"] for s in current["superseded"]] == ["Globex", "Acme"]
    assert all(
        f["fact"] == "Alice works at Initech" for f in answer["facts"]
    ), "a retired fact was returned as a live one"


def test_an_undeclared_relation_gets_no_history(migrated_db):
    """Two facts with different targets on an undeclared relation are two
    facts. Neither is the other's history, and a same-target rewrite there
    is not reported either: the flag is about single-valued relations."""
    conn = connect(migrated_db)
    _employ(conn, "Acme", WHEN[0], relation="advises")
    _employ(conn, "Globex", WHEN[1], relation="advises", session="s2")

    answer = _about(conn, include_superseded=True)

    assert len(answer["facts"]) == 2
    assert all("superseded" not in f for f in answer["facts"])


def test_another_subjects_history_is_not_attached(migrated_db):
    conn = connect(migrated_db)
    _history(conn)
    _employ(conn, "Hooli", WHEN[0], person="Bob", session="b")

    (fact,) = _about(conn, person="Bob", include_superseded=True)["facts"]

    assert "superseded" not in fact


def test_a_fact_stored_closed_appears_in_the_history(migrated_db):
    """An older value told late was never current, and it is still a value
    the relation held: it belongs in the history, retired when the newer
    value took over."""
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    _employ(conn, "Globex", WHEN[3])
    older = _employ(conn, "Acme", WHEN[1], session="s2")

    (fact,) = _about(conn, include_superseded=True)["facts"]

    assert fact["superseded"] == [{
        "fact_id": older, "fact": "Alice works at Acme", "value": "Acme",
        "valid_from": WHEN[1], "retired_at": WHEN[3],
        "retired_on": datetime.fromtimestamp(WHEN[3], tz=UTC)
        .date().isoformat(),
    }]


def test_the_history_is_bounded_and_says_what_it_left_out(migrated_db, monkeypatch):
    conn = connect(migrated_db)
    _history(conn)
    monkeypatch.setattr(qm, "MAX_SUPERSEDED", 1)

    (fact,) = _about(conn, include_superseded=True)["facts"]

    assert [s["value"] for s in fact["superseded"]] == ["Globex"]
    assert fact["superseded_omitted"] == 1


def test_it_is_refused_with_as_of(migrated_db):
    """`as_of` already answers the past, and "retired" relative to a past
    instant is a different list. Refused rather than given a meaning."""
    conn = connect(migrated_db)
    _history(conn)

    answer = _about(conn, include_superseded=True, as_of=WHEN[1])

    assert "include_superseded" in answer["error"] and "as_of" in answer["error"]
    assert "facts" not in answer


def test_it_is_refused_with_known_at(migrated_db):
    conn = connect(migrated_db)
    _history(conn)

    answer = _about(conn, include_superseded=True, known_at=WHEN[1])

    assert "include_superseded" in answer["error"]
