"""Applies the real migration against a real database and checks the schema
it produces, including the search_path bug caught during PR1's own manual
testing (plain tables silently landing in ag_catalog instead of public).

See conftest.py for the migrated_db fixture and the DB-reachability skip.
"""

import os
import subprocess
import sys
from pathlib import Path

from echo_memory.infra.db import GRAPH_NAME, connect

REPO_ROOT = Path(__file__).parent.parent.parent
DATABASE_URL = os.environ.get("ECHO_MEMORY_DATABASE_URL")


def test_plain_tables_land_in_public_schema(migrated_db):
    conn = connect(migrated_db)
    rows = conn.execute(
        "SELECT schemaname, tablename FROM pg_tables "
        "WHERE tablename IN ('audit_entry', 'fact_embedding', 'node_embedding')"
    ).fetchall()
    assert {(schema, table) for schema, table in rows} == {
        ("public", "audit_entry"),
        ("public", "fact_embedding"),
        ("public", "node_embedding"),
    }


def test_graph_labels_created(migrated_db):
    """The labels are vestigial and the chain still has to build them.

    Nothing writes them any more - every node and every fact is a row in
    `public.graph_node` and `public.graph_edge` - but 0001 still creates the
    graph and both labels, and no migration drops the extension yet. 0007 runs
    Cypher against this graph, so a chain that stopped creating it would fail
    there rather than here. This says the extension is still installed and the
    labels are still where the older migrations expect them."""
    conn = connect(migrated_db)
    rows = conn.execute(
        "SELECT name, kind FROM ag_label WHERE graph = "
        "(SELECT graphid FROM ag_graph WHERE name = %s) AND name IN ('Node', 'FACT')",
        (GRAPH_NAME,),
    ).fetchall()
    assert dict(rows) == {"Node": "v", "FACT": "e"}


def test_node_edge_audit_embedding_round_trip(migrated_db):
    """An id minted for an edge is usable as a key from the plain tables.

    The ids come from `public.graph_edge_id_seq` rather than from AGE now, and
    the columns that point at them are bigint, so this writes a fact the way
    the writers do and then reaches it from `audit_entry` and
    `fact_embedding`."""
    conn = connect(migrated_db)

    conn.execute(
        """INSERT INTO public.graph_node (node_id, group_id, name, type, aliases)
           VALUES (nextval('public.graph_node_id_seq'), 'g1', 'Postgres', 'tool', '{}'),
                  (nextval('public.graph_node_id_seq'), 'g1', 'AGE decision',
                   'decision', '{}')"""
    )
    conn.execute(
        """INSERT INTO public.graph_edge
               (edge_id, group_id, start_id, end_id, relation_type, fact,
                confidence, t_valid, t_invalid)
           SELECT nextval('public.graph_edge_id_seq'), 'g1', b.node_id, a.node_id,
                  'uses', 'uses Postgres', 'extracted', 1755600000, NULL
             FROM public.graph_node a, public.graph_node b
            WHERE a.group_id = 'g1' AND a.name = 'Postgres'
              AND b.group_id = 'g1' AND b.name = 'AGE decision'"""
    )
    (edge_row,) = conn.execute(
        "SELECT edge_id FROM public.graph_edge WHERE fact = 'uses Postgres'"
    ).fetchall()
    edge_id = edge_row[0]

    conn.execute(
        "INSERT INTO public.audit_entry "
        "(mutation_type, affected_edge_ids, session_id, summary, group_id) "
        "VALUES ('created', ARRAY[%s]::bigint[], 'sess-1', 'created a fact', 'g1')",
        (edge_id,),
    )
    conn.execute(
        "INSERT INTO public.fact_embedding (edge_id, group_id, embedding) "
        "VALUES (%s, 'g1', (SELECT array_agg(0.0)::vector(384) FROM generate_series(1, 384)))",
        (edge_id,),
    )

    (audit_count,) = conn.execute(
        "SELECT count(*) FROM public.audit_entry WHERE %s = ANY(affected_edge_ids)",
        (edge_id,),
    ).fetchone()
    assert audit_count == 1

    (embedding_count,) = conn.execute(
        "SELECT count(*) FROM public.fact_embedding WHERE edge_id = %s", (edge_id,)
    ).fetchone()
    assert embedding_count == 1


def test_migration_0007_runs_standalone_on_a_connection_without_age(migrated_db):
    """0007 shipped broken and CI could not have caught it.

    Alembic runs a full `upgrade head` on ONE connection, so 0007 inherited
    `LOAD 'age'` from 0003 and its cypher body worked in every test. On a
    database already at 0006 - which is what the trial machine was - only 0007
    runs, on a fresh connection with nothing loaded, and it failed with
    `function cypher(unknown, unknown) does not exist`. 58 facts kept a
    fabricated author for six days as a result.

    This exercises the standalone path: downgrade to 0006, seed the exact rows
    0007 exists to fix, then upgrade on a new connection."""
    env = {**os.environ, "ECHO_MEMORY_DATABASE_URL": DATABASE_URL}
    alembic = [sys.executable, "-m", "alembic"]
    subprocess.run([*alembic, "downgrade", "0006"], cwd=REPO_ROOT, env=env, check=True)

    with connect(DATABASE_URL) as conn:
        conn.execute("LOAD 'age'")
        conn.execute('SET search_path = ag_catalog, "$user", public')
        conn.execute(
            f"""SELECT * FROM cypher('{GRAPH_NAME}', $$
                CREATE (a:ENTITY {{name: 'a', group_id: 'g'}})
                      -[:FACT {{fact: 'f', group_id: 'g', agent_id: 'unknown'}}]->
                       (b:ENTITY {{name: 'b', group_id: 'g'}})
                RETURN 1
            $$) AS (n agtype)"""
        )
        conn.commit()

    # The failing path: a standalone 0007 on its own connection.
    subprocess.run([*alembic, "upgrade", "head"], cwd=REPO_ROOT, env=env, check=True)

    with connect(DATABASE_URL) as conn:
        conn.execute("LOAD 'age'")
        conn.execute('SET search_path = ag_catalog, "$user", public')
        row = conn.execute(
            f"""SELECT * FROM cypher('{GRAPH_NAME}', $$
                MATCH ()-[e:FACT]->() WHERE e.agent_id = 'unknown' RETURN count(e)
            $$) AS (n agtype)"""
        ).fetchone()
    assert int(str(row[0])) == 0, "0007 left an 'unknown' author behind"
