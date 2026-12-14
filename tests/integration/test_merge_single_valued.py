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


def _true_at(conn, moment):
    """The employers the store says the merged entity had at an instant."""
    rows = conn.execute(
        """SELECT t.name
             FROM public.graph_edge e
             JOIN public.graph_node t ON t.node_id = e.end_id
            WHERE e.group_id = %s AND e.relation_type = %s
              AND e.t_valid <= %s
              AND (e.t_invalid IS NULL OR e.t_invalid > %s)
            ORDER BY t.name""",
        (GROUP, RELATION, moment, moment),
    ).fetchall()
    return [r[0] for r in rows]


def _window(conn, fact_id):
    return tuple(conn.execute(
        "SELECT t_valid, t_invalid FROM public.graph_edge WHERE edge_id = %s::bigint",
        (fact_id,),
    ).fetchone())


def test_the_older_value_ends_when_the_newer_one_began_not_when_the_merge_ran(
    migrated_db,
):
    """Acme from EARLIER, Globex from LATER, merged today. Closing Acme at
    the merge's own clock leaves both true from LATER until today, and an
    as-of read anywhere in that stretch returns two values of a relation
    declared to hold one. Review finding."""
    conn = connect(migrated_db)
    _declare(conn)
    acme = _employ(conn, KEEP, "Acme", EARLIER)
    _employ(conn, DROP, "Globex", LATER, session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    assert _window(conn, acme) == (EARLIER, LATER)
    assert _true_at(conn, EARLIER + 3600) == ["Acme"]
    assert _true_at(conn, LATER + 3600) == ["Globex"], (
        "after the newer value took over, the older one was still true"
    )
    assert _true_at(conn, int(time.time())) == ["Globex"]


def test_three_values_each_end_at_their_own_successor(migrated_db):
    """Two live values on the surviving node cannot be declared, so the
    declaration is placed underneath them: this is the store that got there
    some other way, and the merge must still leave a history and not a
    pile closed at one instant."""
    conn = connect(migrated_db)
    first = _employ(conn, KEEP, "Acme", EARLIER)
    second = _employ(conn, KEEP, "Initech", EARLIER + 3600, session="s2")
    _employ(conn, DROP, "Globex", LATER, session="s3")
    conn.execute(
        """INSERT INTO public.relation_cardinality
               (group_id, relation_type, cardinality, declared_by)
           VALUES (%s, %s, 'single', 'test')""",
        (GROUP, RELATION),
    )

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    assert _window(conn, first) == (EARLIER, EARLIER + 3600)
    assert _window(conn, second) == (EARLIER + 3600, LATER)
    assert _true_at(conn, EARLIER + 60) == ["Acme"]
    assert _true_at(conn, EARLIER + 3660) == ["Initech"]
    assert _true_at(conn, LATER + 60) == ["Globex"]


def test_two_values_from_the_same_instant_leave_the_loser_one_second(migrated_db):
    """A tie cannot be ordered by valid time, so the edge id breaks it, and
    the loser must still have been true at some instant."""
    conn = connect(migrated_db)
    _declare(conn)
    acme = _employ(conn, KEEP, "Acme", EARLIER)
    _employ(conn, DROP, "Globex", EARLIER, session="s2")

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    assert _window(conn, acme) == (EARLIER, EARLIER + 1)
    assert _live(conn) == [(KEEP, "Globex")]


def test_an_identical_collision_still_closes_at_the_merges_own_clock(migrated_db):
    """The rule above is for two VALUES. Two identical facts on an
    undeclared relation are one claim made twice, nobody decided either
    stopped being true before the merge found them, and that retirement
    keeps the instant it always had."""
    conn = connect(migrated_db)
    older = _employ(conn, KEEP, "Acme", EARLIER, relation="advises")
    conn.execute(
        """INSERT INTO public.graph_node (node_id, group_id, name, type)
           VALUES (nextval('public.graph_node_id_seq'), %s, %s, 'person')""",
        (GROUP, DROP),
    )
    # The same fact again, from the node about to be folded in.
    conn.execute(
        """INSERT INTO public.graph_edge
               (edge_id, group_id, start_id, end_id, relation_type, fact,
                confidence, t_valid, t_created, project, agent_id)
           SELECT nextval('public.graph_edge_id_seq'), e.group_id, %s::bigint,
                  e.end_id, e.relation_type, e.fact, e.confidence, %s, %s,
                  e.project, e.agent_id
             FROM public.graph_edge e WHERE e.edge_id = %s::bigint""",
        (_id(conn, DROP), LATER, LATER, older),
    )
    before = int(time.time())

    merge(conn, GROUP, "s-merge", _id(conn, KEEP), _id(conn, DROP))

    t_valid, t_invalid = _window(conn, older)
    assert t_valid == EARLIER and t_invalid >= before, (
        "an identical collision was closed in the past, at a moment nobody "
        "decided anything"
    )
