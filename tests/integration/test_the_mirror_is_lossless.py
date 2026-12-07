"""Nothing in AGE is absent from the relational tables.

This is the gate on dropping the extension. Every other check on this branch
compares one reader against another over the properties both know about; a
property AGE holds that `mirror.reconcile` does not copy would pass all of
them and be destroyed by `DROP EXTENSION age`, silently and permanently.

So this asks the database rather than the code: what keys do the label
tables actually carry, and is every one of them projected into a column?

The fixture writes through every path that creates or changes a property on
a node or an edge, because a static reading of `mirror.py` only proves what
the mirror copies, never what the writers produce. The two sets are compared
by name; a writer that adds a property and a mirror that does not copy it
fail here and nowhere else.
"""

from __future__ import annotations

import json

import pytest
from hash_embedder import HashEmbedder

from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "mirror-lossless"

#: AGE node properties, and the `graph_node` column each lands in. A total
#: mapping: a key that is not here fails the test rather than being skipped.
NODE_COLUMNS = {
    "group_id": "group_id",
    "name": "name",
    "type": "type",
    "aliases": "aliases",
}

#: The same for edges. `_EDGE_UPSERT` in `graph/mirror.py` is the other half
#: of this table and the two must agree.
EDGE_COLUMNS = {
    "group_id": "group_id",
    "relation_type": "relation_type",
    "fact": "fact",
    "confidence": "confidence",
    "causal_hint": "causal_hint",
    "causal_hint_origin": "causal_hint_origin",
    "t_valid": "t_valid",
    "t_invalid": "t_invalid",
    "project": "project",
    "agent_id": "agent_id",
    "provenance": "provenance",
}


def _seed(conn):
    """Write through enough paths that the key set is not just CREATE's."""
    e = HashEmbedder()
    write_episode(
        conn, GROUP, "s1",
        [{"name": "billing", "type": "service"},
         {"name": "Razorpay", "type": "vendor"}],
        [{"source": "billing", "target": "Razorpay", "relation_type": "uses",
          "fact": "billing uses Razorpay", "confidence": "extracted",
          "causal_hint": "led_to"}],
        {}, e, assume_new=True, project="echo-mem", agent_id="claude-code",
    )
    # A supersession, so some edge carries t_invalid.
    write_episode(
        conn, GROUP, "s2",
        [{"name": "billing", "type": "service"},
         {"name": "Razorpay", "type": "vendor"}],
        [{"source": "billing", "target": "Razorpay", "relation_type": "uses",
          "fact": "billing uses Razorpay for UPI", "confidence": "extracted"}],
        {}, e, assume_new=False, project="echo-mem", agent_id="claude-code",
    )
    # An alias, which is the one node property a plain CREATE never writes.
    conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH (n:Node {{group_id: $gid, name: 'billing'}})
            SET n.aliases = ['billing service']
            RETURN id(n) $$, %s) AS (i agtype)""",
        (json.dumps({"gid": GROUP}),),
    ).fetchall()
    # causal_hint_origin, which only `cli/infer_causal` ever writes. Set the
    # way it sets it, because this file's whole subject is what the WRITERS
    # produce rather than what the mirror reads.
    conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH ()-[e:FACT {{group_id: $gid}}]->()
            WHERE e.causal_hint IS NOT NULL
            SET e.causal_hint_origin = 'inferred'
            RETURN id(e) $$, %s) AS (i agtype)""",
        (json.dumps({"gid": GROUP}),),
    ).fetchall()
    # And the provenance keys the importer adds after the fact.
    conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH ()-[e:FACT {{group_id: $gid}}]->()
            SET e.provenance = $p RETURN id(e) $$, %s) AS (i agtype)""",
        (json.dumps({
            "gid": GROUP,
            "p": {"session_id": "s1", "source_episode_id": "ep1",
                  "origin": "another-deployment", "origin_t_valid": 1},
        }),),
    ).fetchall()


def _keys(conn, label: str) -> set[str]:
    rows = conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH {'(n:Node)' if label == 'Node' else '()-[n:FACT]->()'}
            WHERE n.group_id = $gid
            RETURN keys(n) $$, %s) AS (k agtype)""",
        (json.dumps({"gid": GROUP}),),
    ).fetchall()
    out: set[str] = set()
    for (k,) in rows:
        out.update(json.loads(str(k)))
    return out


def _columns(conn, table: str) -> set[str]:
    return {
        r[0] for r in conn.execute(
            """SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s""",
            (table,),
        ).fetchall()
    }


def test_the_fixture_produced_the_properties_it_claims_to(migrated_db):
    """An empty or thin key set would make the two tests below vacuous."""
    with connect(migrated_db) as conn:
        _seed(conn)
        node_keys, edge_keys = _keys(conn, "Node"), _keys(conn, "FACT")
    for want in ("aliases", "type"):
        assert want in node_keys, f"no node carries {want}: {sorted(node_keys)}"
    for want in ("t_invalid", "causal_hint", "provenance", "agent_id", "project"):
        assert want in edge_keys, f"no edge carries {want}: {sorted(edge_keys)}"


@pytest.mark.parametrize(
    ("label", "table", "mapping"),
    [("Node", "graph_node", NODE_COLUMNS), ("FACT", "graph_edge", EDGE_COLUMNS)],
)
def test_every_age_property_lands_in_a_column(migrated_db, label, table, mapping):
    """The gate. A key AGE holds and the mirror does not copy is data that
    `DROP EXTENSION age` destroys, and nothing else on this branch would
    notice."""
    with connect(migrated_db) as conn:
        _seed(conn)
        keys = _keys(conn, label)
        columns = _columns(conn, table)

    unmapped = sorted(k for k in keys if k not in mapping)
    assert not unmapped, (
        f"{label} carries {unmapped}, which graph/mirror.py does not project "
        f"into {table}. Dropping AGE would destroy them. Add the column and "
        f"the projection, or add the key here with the column it lands in."
    )
    missing = sorted(c for c in mapping.values() if c not in columns)
    assert not missing, f"{table} has no column {missing}"


@pytest.mark.parametrize(
    ("label", "mapping"),
    [("Node", NODE_COLUMNS), ("FACT", EDGE_COLUMNS)],
)
def test_no_mapping_entry_describes_a_property_that_is_gone(migrated_db, label, mapping):
    """The other direction, so the mapping cannot rot into a list of keys
    that used to exist and quietly admit a new one of the same name."""
    with connect(migrated_db) as conn:
        _seed(conn)
        keys = _keys(conn, label)
    stale = sorted(k for k in mapping if k not in keys)
    assert not stale, (
        f"{label} no longer carries {stale}; the fixture stopped producing "
        f"them, or the writer stopped writing them."
    )
