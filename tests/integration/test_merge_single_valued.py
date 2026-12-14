"""Merging two nodes must not leave two values on a single-valued relation.

`write_episode` keeps a relation declared single-valued at one live value per
subject (#256). A merge is the one operation that moves edges without going
through it: fold "Alice S." into "Alice" and the survivor inherits the dropped
node's employer beside her own. The targets differ, so
`graph_edge_active_uniq` has no objection and nothing else would notice.

The rule is the write path's: the newer by valid time survives, whichever
node it sat on, and the other is retired - not deleted - with an audit row
saying what it said and why it went.
"""

from __future__ import annotations

import time

from hash_embedder import HashEmbedder

from echo_memory.cli.merge import merge
from echo_memory.graph import cardinality
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "g-merge-single"
KEEP, DROP = "Alice", "Alice Sharma"
RELATION = "employed_by"
BASE = int(time.time()) - 30 * 86400
EARLIER, LATER = BASE, BASE + 86400


def _employ(conn, person, employer, valid_from, relation=RELATION, session="s"):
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


def _id(conn, name):
    return conn.execute(
        "SELECT node_id::text FROM public.graph_node WHERE group_id = %s AND name = %s",
        (GROUP, name),
    ).fetchone()[0]


def _live(conn, relation=RELATION):
    rows = conn.execute(
        """SELECT s.name, t.name
             FROM public.graph_edge e
             JOIN public.graph_node s ON s.node_id = e.start_id
             JOIN public.graph_node t ON t.node_id = e.end_id
            WHERE e.group_id = %s AND e.relation_type = %s
              AND e.t_invalid IS NULL
            ORDER BY s.name, t.name""",
        (GROUP, relation),
    ).fetchall()
    return [tuple(r) for r in rows]


def _declare(conn, relation=RELATION):
    cardinality.declare(conn, GROUP, relation, "single", "claude-code")


def test_a_merge_leaves_one_live_value_and_it_is_the_newer(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, KEEP, "Acme", EARLIER)
    _employ(conn, DROP, "Globex", LATER, session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    assert _live(conn) == [(KEEP, "Globex")]


def test_the_newer_value_survives_when_it_was_the_survivors(migrated_db):
    """Valid time decides, not which node was kept."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, KEEP, "Acme", LATER)
    _employ(conn, DROP, "Globex", EARLIER, session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    assert _live(conn) == [(KEEP, "Acme")]


def test_the_retired_value_is_closed_not_deleted_and_audited(migrated_db):
    conn = connect(migrated_db)
    _declare(conn)
    older = _employ(conn, KEEP, "Acme", EARLIER)
    _employ(conn, DROP, "Globex", LATER, session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    t_valid, t_invalid, t_expired = conn.execute(
        """SELECT t_valid, t_invalid, t_expired FROM public.graph_edge
            WHERE edge_id = %s::bigint""",
        (older,),
    ).fetchone()
    assert t_invalid is not None and t_invalid > t_valid, (
        "a zero-width window is invisible to every as-of read"
    )
    assert t_expired is not None

    (row,) = conn.execute(
        """SELECT affected_edge_ids::text[], before_fact, summary
             FROM public.audit_entry
            WHERE group_id = %s AND mutation_type = 'fact_superseded'""",
        (GROUP,),
    ).fetchall()
    assert row[0] == [older]
    assert row[1] == "Alice works at Acme"
    assert "single-valued" in row[2] and "merge" in row[2]


def test_an_undeclared_relation_keeps_both_values_through_a_merge(migrated_db):
    conn = connect(migrated_db)
    _employ(conn, KEEP, "Acme", EARLIER)
    _employ(conn, DROP, "Globex", LATER, session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    assert _live(conn) == [(KEEP, "Acme"), (KEEP, "Globex")]
    superseded = conn.execute(
        """SELECT count(*) FROM public.audit_entry
            WHERE group_id = %s AND mutation_type = 'fact_superseded'""",
        (GROUP,),
    ).fetchone()[0]
    assert superseded == 0


def test_a_merge_retires_nothing_on_a_subject_it_did_not_touch(migrated_db):
    """A second live value on an unrelated subject is not this merge's to
    retire, and an audit row blaming the merge for it would be false."""
    conn = connect(migrated_db)
    _employ(conn, "Bob", "Acme", EARLIER, session="b1")
    _employ(conn, "Bob", "Globex", LATER, session="b2")
    conn.execute(
        """INSERT INTO public.relation_cardinality
               (group_id, relation_type, cardinality, declared_by)
           VALUES (%s, %s, 'single', 'test')""",
        (GROUP, RELATION),
    )
    _employ(conn, KEEP, "Initech", EARLIER, relation="advises", session="s1")
    _employ(conn, DROP, "Hooli", EARLIER, relation="advises", session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    assert _live(conn) == [("Bob", "Acme"), ("Bob", "Globex")]


def test_incoming_edges_of_a_single_valued_relation_all_survive(migrated_db):
    """`single` is per SOURCE. Two people employed by what turns out to be
    one company are two subjects with one value each."""
    conn = connect(migrated_db)
    _declare(conn)
    _employ(conn, "Bob", "Acme", EARLIER)
    _employ(conn, "Carol", "Acme Corporation", LATER, session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, "Acme"), _id(conn, "Acme Corporation"))

    assert _live(conn) == [("Bob", "Acme"), ("Carol", "Acme")]
