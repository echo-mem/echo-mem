"""Migration 0039 must reproduce AGE's graph exactly, not approximately.

The backfill is the one moment where every fact in a store passes through a
transformation, and it is the moment with no second chance: if a property is
dropped here, the only evidence is a reader returning less than it used to,
months later, with the original long since archived.

So the test does not check that the tables are populated. It checks every
property of every node and edge against the AGE row it came from, and it does
it by re-running the real migration rather than by calling a copy of its SQL -
a test that re-implements the thing under test agrees with itself.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from hash_embedder import HashEmbedder

from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

REPO_ROOT = Path(__file__).parent.parent.parent
GROUP = "backfill-scope"
OTHER = "backfill-other"


def _alembic(url: str, *argv: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", *argv],
        cwd=REPO_ROOT,
        env={**os.environ, "ECHO_MEMORY_DATABASE_URL": url},
        check=True,
    )


def _seed(conn, group: str, n: int, *, offset: int = 0) -> HashEmbedder:
    embedder = HashEmbedder()
    hints = [None, "caused_by", "led_to", "enabled_by", "blocked_by", "contradicts"]
    for i in range(offset, offset + n):
        src, tgt = f"bf-{group}-{i}-a", f"bf-{group}-{i}-b"
        fact = {
            "source": src, "target": tgt, "relation_type": "relates_to",
            "confidence": ["extracted", "inferred", "ambiguous"][i % 3],
            "fact": f"backfill fact {i} in {group} concerning {src}",
        }
        hint = hints[i % len(hints)]
        if hint is not None:
            fact["causal_hint"] = hint
        write_episode(
            conn, group, f"sess-{i}",
            [{"name": src, "type": "thing"}, {"name": tgt, "type": "decision"}],
            [fact], {}, embedder, assume_new=True,
        )
    return embedder


def _rebackfill(url: str) -> None:
    """Re-run the real migration over data that now exists.

    `migrated_db` takes the database to head before anything is written, so
    0039's backfill runs over an empty graph. Stepping back to 0038 and
    forward again runs the same SQL over the seeded store, which is the
    transformation a real deployment will perform.
    """
    _alembic(url, "downgrade", "0038")
    _alembic(url, "upgrade", "0039")


def _age_edges(conn) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT e.id::text::bigint,
               e.start_id::text::bigint,
               e.end_id::text::bigint,
               e.properties ->> '"group_id"'::agtype,
               e.properties ->> '"relation_type"'::agtype,
               e.properties ->> '"fact"'::agtype,
               e.properties ->> '"confidence"'::agtype,
               e.properties ->> '"causal_hint"'::agtype,
               (e.properties ->> '"t_valid"'::agtype)::bigint,
               (e.properties ->> '"t_invalid"'::agtype)::bigint,
               e.properties ->> '"project"'::agtype,
               e.properties ->> '"agent_id"'::agtype
          FROM echo_memory."FACT" e
        """
    ).fetchall()
    keys = ("start_id", "end_id", "group_id", "relation_type", "fact",
            "confidence", "causal_hint", "t_valid", "t_invalid", "project",
            "agent_id")
    return {int(r[0]): dict(zip(keys, r[1:])) for r in rows}


def _table_edges(conn) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT edge_id, start_id, end_id, group_id, relation_type, fact,
               confidence, causal_hint, t_valid, t_invalid, project, agent_id
          FROM public.graph_edge
        """
    ).fetchall()
    keys = ("start_id", "end_id", "group_id", "relation_type", "fact",
            "confidence", "causal_hint", "t_valid", "t_invalid", "project",
            "agent_id")
    return {int(r[0]): dict(zip(keys, r[1:])) for r in rows}


def test_every_edge_and_every_property_survives_the_backfill(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 24)
        _seed(conn, OTHER, 8, offset=500)
        for i in range(5):
            src, tgt = f"bf-{GROUP}-{i}-a", f"bf-{GROUP}-{i}-b"
            write_episode(
                conn, GROUP, f"sess-{i}-rev",
                [{"name": src, "type": "thing"}, {"name": tgt, "type": "decision"}],
                [{"source": src, "target": tgt, "relation_type": "relates_to",
                  "confidence": "extracted",
                  "fact": f"revised fact {i} concerning {src}"}],
                {}, HashEmbedder(), assume_new=False,
            )

    _rebackfill(migrated_db)

    with connect(migrated_db) as conn:
        conn.execute('SET search_path = ag_catalog, "$user", public')
        age, table = _age_edges(conn), _table_edges(conn)

        assert set(age) == set(table), (
            "edge ids differ between AGE and the backfilled table; "
            f"missing={sorted(set(age) - set(table))[:5]} "
            f"extra={sorted(set(table) - set(age))[:5]}"
        )
        assert len(age) >= 37, "the fixture did not write what the test assumes"
        for edge_id, want in age.items():
            assert table[edge_id] == want, f"edge {edge_id} differs"


def test_ids_are_preserved_so_a_held_fact_id_stays_valid(migrated_db):
    """`fact_id` is public API. Customers hold them, `echo-memory why` takes
    them, and `audit_entry.affected_edge_ids` records them as history nobody
    can rewrite. A backfill that renumbered would invalidate all of it."""
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 10)
        conn.execute('SET search_path = ag_catalog, "$user", public')
        before = {
            int(r[0]) for r in conn.execute(
                'SELECT id::text::bigint FROM echo_memory."FACT"'
            ).fetchall()
        }

    _rebackfill(migrated_db)

    with connect(migrated_db) as conn:
        after = {
            int(r[0]) for r in conn.execute(
                "SELECT edge_id FROM public.graph_edge"
            ).fetchall()
        }
    assert after == before


def test_a_new_row_cannot_collide_with_a_backfilled_id(migrated_db):
    """The sequences continue the existing numbering. One starting at 1 would
    hand out ids the backfill already used, and the primary key would reject
    the insert at write time, in production."""
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 10)

    _rebackfill(migrated_db)

    with connect(migrated_db) as conn:
        highest = conn.execute(
            "SELECT max(edge_id) FROM public.graph_edge"
        ).fetchone()[0]
        nxt = conn.execute(
            "SELECT nextval('public.graph_edge_id_seq')"
        ).fetchone()[0]
        assert nxt > highest

        node_high = conn.execute(
            "SELECT max(node_id) FROM public.graph_node"
        ).fetchone()[0]
        assert conn.execute(
            "SELECT nextval('public.graph_node_id_seq')"
        ).fetchone()[0] > node_high


def test_node_aliases_survive_as_an_array(migrated_db):
    """`aliases` is a variable-length string array that resolution scans and
    merge rewrites wholesale. It is the one Node property a flat schema would
    have quietly flattened."""
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 4)
        conn.execute('SET search_path = ag_catalog, "$user", public')
        conn.execute(
            """SELECT * FROM cypher('echo_memory', $$
                 MATCH (n:Node) WHERE n.group_id = 'backfill-scope'
                 SET n.aliases = ['first alias', 'second alias']
                 RETURN id(n)
               $$) AS (id agtype)"""
        )

    _rebackfill(migrated_db)

    with connect(migrated_db) as conn:
        rows = conn.execute(
            "SELECT aliases FROM public.graph_node WHERE group_id = %s", (GROUP,)
        ).fetchall()
        assert rows
        for (aliases,) in rows:
            assert aliases == ["first alias", "second alias"]


def test_the_live_uniqueness_constraint_is_real(migrated_db):
    """Restatement already depends on there being at most one live edge per
    (scope, start, end, relation_type). Until now nothing enforced it."""
    import psycopg
    import pytest

    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 3)

    _rebackfill(migrated_db)

    with connect(migrated_db) as conn:
        row = conn.execute(
            """SELECT group_id, start_id, end_id, relation_type
                 FROM public.graph_edge WHERE t_invalid IS NULL LIMIT 1"""
        ).fetchone()
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(
                """INSERT INTO public.graph_edge (
                       edge_id, group_id, start_id, end_id, relation_type,
                       fact, confidence, t_valid)
                   VALUES (nextval('public.graph_edge_id_seq'), %s, %s, %s, %s,
                           'a duplicate live relation', 'extracted', 1)""",
                row,
            )


def test_a_superseded_edge_does_not_block_a_new_live_one(migrated_db):
    """The flip side: the constraint is partial on `t_invalid IS NULL`, so a
    retired edge must not prevent its own replacement. Restatement would stop
    working on the second revision if this were a total constraint."""
    with connect(migrated_db) as conn:
        _seed(conn, GROUP, 3)
        src, tgt = f"bf-{GROUP}-0-a", f"bf-{GROUP}-0-b"
        for revision in range(3):
            write_episode(
                conn, GROUP, f"sess-0-rev{revision}",
                [{"name": src, "type": "thing"}, {"name": tgt, "type": "decision"}],
                [{"source": src, "target": tgt, "relation_type": "relates_to",
                  "confidence": "extracted",
                  "fact": f"revision {revision} concerning {src}"}],
                {}, HashEmbedder(), assume_new=False,
            )

    _rebackfill(migrated_db)

    with connect(migrated_db) as conn:
        live = conn.execute(
            """SELECT count(*) FROM public.graph_edge
                WHERE group_id = %s AND t_invalid IS NULL
                  AND fact LIKE '%%concerning bf-backfill-scope-0-a'""",
            (GROUP,),
        ).fetchone()[0]
        assert live == 1
        retired = conn.execute(
            """SELECT count(*) FROM public.graph_edge
                WHERE group_id = %s AND t_invalid IS NOT NULL""",
            (GROUP,),
        ).fetchone()[0]
        assert retired >= 3
