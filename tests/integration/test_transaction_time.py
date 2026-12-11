"""Two times, and the one question valid time alone could never answer.

The store has carried `t_valid`/`t_invalid` since migration 0001 and called
itself bitemporal. It was not: one window cannot distinguish a fact that
stopped being true from a fact that was never true and was believed anyway.
Migration 0040 adds `t_created`/`t_expired`, and this is the test that the
distinction is real rather than two more columns.
"""

from __future__ import annotations

import time

from hash_embedder import HashEmbedder

from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval.query_memory import query_memory

GROUP = "memory:bitemporal"

DAY = 86_400


def _write(conn, embedder, fact_text, valid_from=None, session="t-1"):
    fact = {
        "source": "dugout", "target": "plan", "relation_type": "is_on",
        "fact": fact_text, "confidence": "extracted",
    }
    if valid_from is not None:
        fact["valid_from"] = valid_from
    return write_episode(
        conn,
        group_id=GROUP,
        session_id=session,
        entities=[{"name": "dugout", "type": "customer"},
                  {"name": "plan", "type": "concept"}],
        facts=[fact],
        resolutions=None,
        embedder=embedder,
        assume_new=True,
    )


def _props(conn, edge_id):
    """The four instants, read as the bigint columns they are.

    This used to decode agtype, where an absent property comes back as the
    four characters `null` rather than as SQL NULL. Over columns there is no
    such distinction to undo.
    """
    row = conn.execute(
        """SELECT t_valid, t_invalid, t_created, t_expired
             FROM public.graph_edge
            WHERE edge_id = %s::bigint""",
        (str(edge_id),),
    ).fetchone()
    return [None if v is None else int(v) for v in row]


def test_a_fresh_fact_carries_four_fields(migrated_db):
    conn = connect(migrated_db)
    result = _write(conn, HashEmbedder(), "dugout is on the free plan")
    t_valid, t_invalid, t_created, t_expired = _props(conn, result["edges_created"][0])

    assert t_invalid is None and t_expired is None
    # Equal by default, and that default is the whole of what the store could
    # express before: told now about something true now.
    assert t_valid == t_created


def test_a_fact_true_before_we_were_told_separates_the_two_times(migrated_db):
    """The case valid time alone gets wrong.

    The plan changed a week ago; we are writing it today. Valid time has to
    say last week. Transaction time has to say today, because that is when
    this store could first have answered with it.
    """
    conn = connect(migrated_db)
    last_week = int(time.time()) - 7 * DAY
    result = _write(conn, HashEmbedder(), "dugout is on the paid plan",
                    valid_from=last_week)
    t_valid, _, t_created, _ = _props(conn, result["edges_created"][0])

    assert t_valid == last_week
    assert t_created > t_valid
    assert t_created >= int(time.time()) - 60


def test_a_correction_reads_as_a_correction_not_as_a_change(migrated_db):
    """The predecessor was written today and the replacement is backdated to
    before it, so the predecessor was never true. That is a mistake, not a
    change in the world, and the two windows say so differently.

    The valid window is clamped to zero length rather than being allowed to
    close before it opened: `t_invalid < t_valid` would make every as-of
    predicate in the read path exclude the fact by accident instead of by
    statement.
    """
    conn = connect(migrated_db)
    embedder = HashEmbedder()
    first = _write(conn, embedder, "dugout is on the free plan", session="t-a")
    old_edge = first["edges_created"][0]
    t_valid_old = _props(conn, old_edge)[0]

    three_days_ago = int(time.time()) - 3 * DAY
    _write(conn, embedder, "dugout is on the paid plan",
           valid_from=three_days_ago, session="t-b")

    t_valid, t_invalid, t_created, t_expired = _props(conn, old_edge)
    # Never true: the window opened and closed at the same instant.
    assert t_invalid == t_valid_old == t_valid
    # Believed anyway, and for how long is readable.
    assert t_created == t_valid
    assert t_expired is not None and t_expired >= t_created


def test_a_real_change_closes_the_valid_window_where_it_happened(migrated_db):
    """The other half: a predecessor that WAS true, replaced by something
    true later. Here the valid window closes at the change and the
    transaction window closes now, and they are different instants."""
    conn = connect(migrated_db)
    embedder = HashEmbedder()
    a_week_ago = int(time.time()) - 7 * DAY
    first = _write(conn, embedder, "dugout is on the free plan",
                   valid_from=a_week_ago, session="t-a")
    old_edge = first["edges_created"][0]

    three_days_ago = int(time.time()) - 3 * DAY
    _write(conn, embedder, "dugout is on the paid plan",
           valid_from=three_days_ago, session="t-b")

    t_valid, t_invalid, _, t_expired = _props(conn, old_edge)
    assert t_valid == a_week_ago
    assert t_invalid == three_days_ago
    assert t_expired is not None and t_expired > t_invalid


def test_as_of_and_known_at_answer_different_questions(migrated_db):
    """The point of the whole change.

    Asked what was TRUE two days ago, the backdated fact is the answer: it
    was true then, whatever this store knew. Asked what this store ASSERTED
    two days ago, the answer is nothing at all - it held no such fact yet,
    and returning one would be a store rewriting its own history.
    """
    conn = connect(migrated_db)
    embedder = HashEmbedder()
    a_week_ago = int(time.time()) - 7 * DAY
    _write(conn, embedder, "dugout is on the free plan",
           valid_from=a_week_ago, session="t-a")

    three_days_ago = int(time.time()) - 3 * DAY
    _write(conn, embedder, "dugout is on the paid plan",
           valid_from=three_days_ago, session="t-b")

    two_days_ago = int(time.time()) - 2 * DAY

    true_then = query_memory(
        conn, GROUP, "what plan is dugout on", 5, embedder, as_of=two_days_ago
    )
    assert any("paid plan" in f["fact"] for f in true_then["facts"]), true_then

    # Both facts were WRITTEN today, so two days ago this store asserted
    # neither. An empty answer is the correct one and the one valid time
    # could never give.
    believed_then = query_memory(
        conn, GROUP, "what plan is dugout on", 5, embedder, known_at=two_days_ago
    )
    assert believed_then["facts"] == [], believed_then

    believed_now = query_memory(
        conn, GROUP, "what plan is dugout on", 5, embedder,
        known_at=int(time.time()),
    )
    texts = [f["fact"] for f in believed_now["facts"]]
    assert any("paid plan" in t for t in texts), texts


def test_a_future_valid_from_is_refused(migrated_db):
    conn = connect(migrated_db)
    result = _write(
        conn, HashEmbedder(), "dugout renews next year",
        valid_from=int(time.time()) + 365 * DAY,
    )
    assert result["stored"] is False
    assert result["not_stored"] == "refused"
    assert "future" in result["error"]


def test_a_non_integer_valid_from_is_refused(migrated_db):
    conn = connect(migrated_db)
    result = _write(conn, HashEmbedder(), "dugout changed plan", valid_from="yesterday")
    assert result["stored"] is False
    assert "valid_from" in result["error"]
