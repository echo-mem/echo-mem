"""A fact has two times, and every writer and reader has to know about both.

Adding `t_created`/`t_expired` is the easy half. The half that goes wrong is
the places that were written when there was only one pair: a second writer
that retires a fact by moving only the valid window, and a reader that can
answer the valid-time question and silently answers it when asked the other
one.

Both cases below were found by reading rather than by a failure, because
neither produces one: the row is written, the query returns rows, and the
answer is to a question nobody asked.
"""

from __future__ import annotations

from hash_embedder import HashEmbedder

from echo_memory.cli.merge import merge
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval import query_memory as qm

GROUP = "two-times"


def _write(conn, embedder, session, source, target, fact):
    return write_episode(
        conn, GROUP, session,
        [{"name": source, "type": "thing"}, {"name": target, "type": "thing"}],
        [{"source": source, "target": target, "relation_type": "uses",
          "confidence": "extracted", "fact": fact}],
        {}, embedder, assume_new=True,
    )


def _node_id(conn, name):
    row = conn.execute(
        "SELECT node_id::text FROM public.graph_node WHERE group_id = %s AND name = %s",
        (GROUP, name),
    ).fetchone()
    return row[0] if row else None


def test_a_merge_retirement_closes_both_windows(migrated_db):
    """`merge` retires a colliding duplicate. It must stop asserting it too.

    `_retire_collisions` moved `t_invalid` and left `t_expired` NULL, so the
    retired duplicate went on reading as currently ASSERTED for ever while
    reading as no longer TRUE. A `known_at` audit would have returned both
    halves of a merge the store had already resolved.
    """
    with connect(migrated_db) as conn:
        e = HashEmbedder()
        _write(conn, e, "s1", "Acme Corp", "Postgres", "Acme Corp uses Postgres")
        _write(conn, e, "s2", "Acme Inc", "Postgres", "Acme Inc uses Postgres")
        merge(conn, GROUP, "s3", _node_id(conn, "Acme Corp"), _node_id(conn, "Acme Inc"))

        rows = conn.execute(
            """SELECT edge_id::text, t_invalid, t_expired
                 FROM public.graph_edge
                WHERE group_id = %s AND t_invalid IS NOT NULL""",
            (GROUP,),
        ).fetchall()
        assert rows, "the merge retired nothing, so this proves nothing"
        for edge_id, t_invalid, t_expired in rows:
            assert t_expired is not None, (
                f"fact {edge_id} stopped being true at {t_invalid} and is "
                f"still recorded as asserted; a known_at read would return it"
            )


def test_a_known_at_read_does_not_go_through_the_index(migrated_db, monkeypatch):
    """The segment holds `t_valid` and `t_invalid` and nothing else.

    Asked a transaction-time question it would answer the valid-time one,
    which is a wrong answer shaped exactly like a right one. So the read
    declines the index instead, and this asserts the ABSENCE of that call -
    a wrong answer is not the lack of a right one.
    """
    with connect(migrated_db) as conn:
        e = HashEmbedder()
        _write(conn, e, "s1", "Acme Corp", "Postgres", "Acme Corp uses Postgres")

        called: list[str] = []

        def _refuse(*args, **kwargs):
            called.append("scoped_search")
            raise AssertionError("the index must not serve a known_at read")

        monkeypatch.setattr(qm.index_reader, "scoped_search", _refuse)
        monkeypatch.setattr(qm.index_config, "enabled", lambda: True)

        out = qm.query_memory(conn, GROUP, "Postgres", 5, e, known_at=2**31)
        assert not called, "the index was asked a transaction-time question"
        assert isinstance(out, dict)

        # And the other direction, so this test cannot pass by the index being
        # off: without known_at the same call DOES reach it.
        try:
            qm.query_memory(conn, GROUP, "Postgres", 5, e)
        except AssertionError:
            pass
        else:
            raise AssertionError(
                "the index was not consulted even without known_at, so the "
                "assertion above says nothing about known_at"
            )
