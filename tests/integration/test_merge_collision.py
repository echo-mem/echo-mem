"""Merging two entities that both point at a third, the same way.

`graph_edge_active_uniq` is UNIQUE (group_id, start_id, end_id,
relation_type) WHERE t_invalid IS NULL. AGE has no such index, so merging B
into A when both held a live edge of the same type to the same node C simply
produced two identical live edges and nothing complained. Migration 0039's
tables do complain, and `merge.py` had no handler because the situation could
not previously arise.

It is deterministic rather than a race: nothing concurrent is needed, only
two facts of a shape a user can easily create.
"""

from __future__ import annotations

import json

from hash_embedder import HashEmbedder

from echo_memory.cli.merge import merge
from echo_memory.infra.db import GRAPH_NAME as GRAPH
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
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH (n:Node {{group_id: $gid}}) WHERE n.name = $name RETURN id(n)
        $$, %s) AS (i agtype)""",
        (json.dumps({"gid": GROUP, "name": name}),),
    ).fetchone()
    return str(row[0]) if row else None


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
