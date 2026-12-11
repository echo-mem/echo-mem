"""0046 must drop AGE on a store that HAS history, not only on a fresh one.

This is the fourth time this class has shipped in this project, and the
first three are on the record:

  - 0007 inherited `LOAD 'age'` from 0003 and passed every test, because a
    suite migrating from base ran 0003 first in the same session. A store at
    0006 ran 0007 alone and died. 58 facts kept a fabricated author for six
    days.
  - 0030 and 0033 named `graphid` without setting `search_path`, and passed
    for the same reason: a predecessor's `SET` was still in force.
    `tests/unit/test_migration_search_path.py` is the gate that came out of
    it, and its docstring states the rule plainly - "a real deployment does
    not migrate from base, it resumes from wherever it is".
  - 0046, here. Its guard refused to drop AGE if the label tables held any
    rows. That is true of EVERY real store - AGE was the system of record,
    so an upgraded deployment holds its whole history there, mirrored into
    `graph_node`/`graph_edge` by 0039 and by every write since - and false
    only of a database created moments earlier by the test fixture. The
    migration could not run anywhere it was needed, and no test could see
    it.

The existing gate is a static scan and cannot catch a guard that is wrong
about data. This one is dynamic: it builds the state a real deployment is
in and runs the migration against it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.db import connect

REPO_ROOT = Path(__file__).parent.parent.parent
GROUP = "age-history"


def _alembic(url: str, *argv: str):
    env = {**os.environ, "ECHO_MEMORY_DATABASE_URL": url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *argv],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )


def _seed_age(conn, *, mirrored: bool) -> None:
    """Put a fact in AGE's label tables, the way a pre-cutover store has it.

    `mirrored=True` also writes the matching relational rows with the same
    ids, which is what 0039's backfill and every write since produced. That
    is a store 0046 may drop AGE from. `mirrored=False` is a row that exists
    ONLY in AGE, which is the thing 0046 must refuse to destroy.
    """
    conn.execute("LOAD 'age'")
    conn.execute('SET search_path = ag_catalog, "$user", public')
    row = conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            CREATE (a:Node {{name: 'alpha', type: 'thing', group_id: '{GROUP}'}})
                  -[e:FACT {{fact: 'alpha relates to beta', group_id: '{GROUP}',
                             relation_type: 'relates_to', confidence: 'extracted',
                             t_valid: 1}}]->
                   (b:Node {{name: 'beta', type: 'thing', group_id: '{GROUP}'}})
            RETURN id(a), id(b), id(e)
        $$) AS (a agtype, b agtype, e agtype)"""
    ).fetchone()
    if not mirrored:
        return
    a, b, e = (int(str(v)) for v in row)
    conn.execute(
        """INSERT INTO public.graph_node (node_id, group_id, name, type)
           VALUES (%s, %s, 'alpha', 'thing'), (%s, %s, 'beta', 'thing')""",
        (a, GROUP, b, GROUP),
    )
    conn.execute(
        """INSERT INTO public.graph_edge
               (edge_id, group_id, start_id, end_id, relation_type, fact,
                confidence, t_valid)
           VALUES (%s, %s, %s, %s, 'relates_to', 'alpha relates to beta',
                   'extracted', 1)""",
        (e, GROUP, a, b),
    )


def test_a_store_whose_history_is_mirrored_can_drop_age(migrated_db):
    """The case the first guard refused: every upgraded deployment."""
    assert _alembic(migrated_db, "downgrade", "0045").returncode == 0
    with connect(migrated_db) as conn:
        _seed_age(conn, mirrored=True)
        held = conn.execute(f'SELECT count(*) FROM {GRAPH}."FACT"').fetchone()[0]
    assert held == 1, "the fixture put nothing in AGE, so this proves nothing"

    done = _alembic(migrated_db, "upgrade", "head")
    assert done.returncode == 0, (
        "0046 refused a store whose AGE rows are all mirrored, which is every "
        f"real deployment:\n{done.stderr[-2000:]}"
    )

    with connect(migrated_db) as conn:
        assert conn.execute(
            "SELECT count(*) FROM pg_extension WHERE extname = 'age'"
        ).fetchone()[0] == 0, "the extension survived"
        assert conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
        ).fetchone()[0] == 1, "the fact did not survive"


def test_a_fact_only_age_holds_stops_the_drop(migrated_db):
    """The guard still guards. An AGE row with no relational counterpart is
    data this migration would destroy, and it must refuse rather than take
    the operator's word that the mirror is complete."""
    assert _alembic(migrated_db, "downgrade", "0045").returncode == 0
    with connect(migrated_db) as conn:
        _seed_age(conn, mirrored=False)

    refused = _alembic(migrated_db, "upgrade", "head")
    assert refused.returncode != 0, "0046 dropped a fact nothing else held"
    assert "do not have, or do not agree with" in refused.stderr, refused.stderr[-2000:]


def test_a_retraction_only_age_knows_about_stops_the_drop(migrated_db):
    """The case an id-only guard could not see.

    A retraction is an UPDATE, not an insert: `SET e.t_invalid` leaves the
    edge id alone. So an AGE edge retracted after its mirror row was written
    satisfies any check that only asks whether the id exists on both sides -
    and dropping the extension would destroy the only record that the fact
    was ever retracted, leaving the mirror row reading as live.

    For a store whose subject is retraction correctness, that is the worst
    available outcome, and it is silent: the migration reports success.
    """
    assert _alembic(migrated_db, "downgrade", "0045").returncode == 0
    with connect(migrated_db) as conn:
        _seed_age(conn, mirrored=True)
        # Retract in AGE only, exactly as a pre-cutover writer would have.
        conn.execute("LOAD 'age'")
        conn.execute('SET search_path = ag_catalog, "$user", public')
        conn.execute(
            f"""SELECT * FROM cypher('{GRAPH}', $$
                MATCH ()-[e:FACT]->() WHERE e.group_id = '{GROUP}'
                SET e.t_invalid = 99 RETURN id(e)
            $$) AS (i agtype)"""
        ).fetchall()
        live = conn.execute(
            "SELECT t_invalid FROM public.graph_edge WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]
    assert live is None, "the fixture retracted the mirror too, so this proves nothing"

    refused = _alembic(migrated_db, "upgrade", "head")
    assert refused.returncode != 0, (
        "0046 dropped AGE while it held a retraction the tables do not, so "
        "the fact now reads as live and nothing records that it was retracted"
    )
    assert "do not have, or do not agree with" in refused.stderr, refused.stderr[-2000:]


@pytest.mark.parametrize("mirrored", [True, False])
def test_the_fixture_really_writes_to_age(migrated_db, mirrored):
    """Both cases above rest on the seed reaching AGE. If Cypher silently
    wrote nothing, one test would pass for the wrong reason and the other
    would fail for one."""
    assert _alembic(migrated_db, "downgrade", "0045").returncode == 0
    with connect(migrated_db) as conn:
        _seed_age(conn, mirrored=mirrored)
        conn.execute("LOAD 'age'")
        conn.execute('SET search_path = ag_catalog, "$user", public')
        nodes = conn.execute(f'SELECT count(*) FROM {GRAPH}."Node"').fetchone()[0]
        edges = conn.execute(f'SELECT count(*) FROM {GRAPH}."FACT"').fetchone()[0]
        mirror = conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]
    assert (nodes, edges) == (2, 1)
    assert mirror == (1 if mirrored else 0)
