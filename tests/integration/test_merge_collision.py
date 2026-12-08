"""Merging two entities that both point at a third, the same way.

`graph_edge_active_uniq` is UNIQUE (group_id, start_id, end_id,
relation_type) WHERE t_invalid IS NULL. AGE had no such index, so merging B
into A when both held a live edge of the same type to the same node C simply
produced two identical live edges and nothing complained. Migration 0039's
tables do complain, and `merge.py` had no handler because the situation could
not previously arise.

It is deterministic rather than a race: nothing concurrent is needed, only
two facts of a shape a user can easily create.
"""

from __future__ import annotations

import psycopg
import pytest
from hash_embedder import HashEmbedder

from echo_memory.cli.merge import merge
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "merge-collide"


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
        """SELECT node_id::text FROM public.graph_node
            WHERE group_id = %s AND name = %s""",
        (GROUP, name),
    ).fetchone()
    return row[0] if row else None


def _live_edges(conn):
    return conn.execute(
        "SELECT count(*) FROM public.graph_edge "
        " WHERE group_id = %s AND t_invalid IS NULL",
        (GROUP,),
    ).fetchone()[0]


def test_a_merge_that_would_duplicate_a_live_edge_retires_the_older(migrated_db):
    with connect(migrated_db) as conn:
        e = HashEmbedder()
        # Two distinct entities, each asserting the same relation to the same
        # third entity. Legal, ordinary, and the shape that collides.
        _write(conn, e, "s1", "Acme Corp", "Postgres", "Acme Corp uses Postgres")
        _write(conn, e, "s2", "Acme Inc", "Postgres", "Acme Inc uses Postgres")

        assert _live_edges(conn) == 2

        merge(conn, GROUP, "s-merge", _node_id(conn, "Acme Corp"), _node_id(conn, "Acme Inc"))

        # One survives live, the other is retired rather than deleted: the
        # claim stays in history with its own validity interval.
        assert _live_edges(conn) == 1, (
            "after the merge both edges run between the same pair with the same "
            "relation_type, so exactly one may remain live"
        )
        total = conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]
        assert total == 2, f"the retired edge must survive as history, saw {total} rows"


def test_the_retired_edge_has_a_usable_validity_interval(migrated_db):
    """Not a zero-width one, which would make it invisible rather than retired.

    Setting `t_invalid` to the survivor's `t_valid` produces `t_invalid ==
    t_valid` whenever the two were written in the same second, and the live
    clause then excludes the edge at EVERY instant: `t_valid <= as_of` fails
    below it and `t_invalid > as_of` fails at and above it. The fact would not
    retire, it would vanish from every as-of read ever taken.
    """
    with connect(migrated_db) as conn:
        e = HashEmbedder()
        _write(conn, e, "s1", "Acme Corp", "Postgres", "Acme Corp uses Postgres")
        _write(conn, e, "s2", "Acme Inc", "Postgres", "Acme Inc uses Postgres")
        merge(conn, GROUP, "s-merge", _node_id(conn, "Acme Corp"), _node_id(conn, "Acme Inc"))

        row = conn.execute(
            "SELECT t_valid, t_invalid FROM public.graph_edge "
            " WHERE group_id = %s AND t_invalid IS NOT NULL",
            (GROUP,),
        ).fetchone()

    assert row is not None, "nothing was retired"
    t_valid, t_invalid = int(row[0]), int(row[1])
    assert t_invalid > t_valid, (
        f"t_invalid ({t_invalid}) must be strictly after t_valid ({t_valid}); equal values "
        "give a zero-width interval that is excluded at every instant"
    )


def test_a_merge_takes_the_same_lock_a_write_takes(migrated_db):
    """`merge.py` took no lock at all until the relational graph made the
    omission observable.

    `write_episode` serialises on `pg_advisory_xact_lock(hashtext('episode|'
    || group_id))`. A merge racing a write used to produce a duplicate live
    edge that AGE permitted and nobody noticed; `graph_edge_active_uniq`
    turns the same race into a unique violation, which is louder but is
    still a user losing a merge to a write that landed mid-way.

    Asserted by holding the key from another connection and watching the
    merge wait for it, rather than by looking for the call: a lock taken on
    a different key, or taken after the first write, would pass a grep and
    fail here.
    """
    with connect(migrated_db) as conn:
        e = HashEmbedder()
        _write(conn, e, "s1", "Acme Corp", "Postgres", "Acme Corp uses Postgres")
        _write(conn, e, "s2", "Acme Inc", "Postgres", "Acme Inc uses Postgres")
        keep = _node_id(conn, "Acme Corp")
        drop = _node_id(conn, "Acme Inc")

    # The holder needs an explicit transaction for the same reason the merge
    # does: these connections are autocommit, and an xact lock taken outside
    # a transaction is released by the statement that took it. Getting this
    # wrong makes the test pass against a merge that holds no lock at all,
    # which is exactly what it did on the first run.
    with connect(migrated_db) as holder, holder.transaction():
        holder.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{GROUP}",)
        )
        with connect(migrated_db) as conn:
            conn.execute("SET lock_timeout = '750ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                merge(conn, GROUP, "s-merge", keep, drop)


def test_a_merge_that_fails_part_way_leaves_nothing_behind(migrated_db):
    """The transaction, tested by what it rolls back.

    `test_a_merge_takes_the_same_lock_a_write_takes` proves the merge WAITS
    for the lock, and that is all it proves: acquiring an xact lock blocks
    whether or not the acquirer is in a transaction, so it passes even
    against a merge that takes the lock and drops it in the same statement.
    This is the other half. Both the lock being held for the duration and the
    merge being atomic follow from the same `with conn.transaction()`, so a
    test that pins the rollback pins the lock too.

    The failure is injected at the last write rather than the first, because
    a merge that fails before it has changed anything would pass this test
    with no transaction at all.
    """
    with connect(migrated_db) as conn:
        e = HashEmbedder()
        _write(conn, e, "s1", "Acme Corp", "Postgres", "Acme Corp uses Postgres")
        _write(conn, e, "s2", "Acme Inc", "Redis", "Acme Inc uses Redis")
        keep, drop = _node_id(conn, "Acme Corp"), _node_id(conn, "Acme Inc")

        before = _state(conn, keep, drop)

        def _boom(*a, **kw):
            raise RuntimeError("injected after every write in the merge")

        import echo_memory.cli.merge as merge_module

        original = merge_module.graph_epoch.bump_epoch
        merge_module.graph_epoch.bump_epoch = _boom
        try:
            with pytest.raises(RuntimeError, match="injected"):
                merge(conn, GROUP, "s-merge", keep, drop)
        finally:
            merge_module.graph_epoch.bump_epoch = original

        assert _state(conn, keep, drop) == before, (
            "the merge failed part way and left the store changed"
        )


def _state(conn, keep: str, drop: str) -> dict:
    """Everything a merge touches, so a rollback can be checked as a whole."""
    return {
        "aliases": conn.execute(
            "SELECT aliases FROM public.graph_node WHERE node_id = %s", (int(keep),)
        ).fetchone(),
        "dropped_node_exists": conn.execute(
            "SELECT count(*) FROM public.graph_node WHERE node_id = %s", (int(drop),)
        ).fetchone()[0],
        "endpoints": sorted(
            conn.execute(
                """SELECT edge_id, start_id, end_id, t_invalid
                     FROM public.graph_edge WHERE group_id = %s ORDER BY edge_id""",
                (GROUP,),
            ).fetchall()
        ),
        "embeddings": conn.execute(
            "SELECT count(*) FROM public.node_embedding WHERE node_id = %s",
            (int(drop),),
        ).fetchone()[0],
        "audit": conn.execute(
            "SELECT count(*) FROM public.audit_entry WHERE session_id = 's-merge'"
        ).fetchone()[0],
    }
