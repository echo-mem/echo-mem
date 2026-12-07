"""`mirror.reconcile` must agree with AGE after every verb.

0039 froze its copy of the graph at migration time because the write path was
left alone. This is the piece that unfreezes it, so the test has to cover all
three things a write can do - create, change, remove - and not just the easy
one.

The delete case matters most and is the one a dual-write design usually gets
wrong: after AGE has dropped the row there are no values left to copy, so a
"write the same values here too" approach has nothing to write and silently
leaves the mirror holding a fact that no longer exists. Reconciling by id
handles it because the absence IS the information.
"""

from __future__ import annotations

from fake_embedder import REFERENCE, VectorEmbedder, unit_vector_at_angle

from echo_memory.graph import mirror
from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "mirror-test"
SUBJECT = "Zarquon"
FACT = "Zarquon shipped the migration"
LATER = "Zarquon reverted the migration"


def _embedder():
    # write_episode prepends the entity names before embedding, so the key is
    # the composed text and not the fact alone. Registering both shapes keeps
    # the fixture working whichever convention a caller goes through.
    return VectorEmbedder(
        {
            SUBJECT: REFERENCE,
            "Migration": unit_vector_at_angle(0.1),
            FACT: REFERENCE,
            LATER: unit_vector_at_angle(0.2),
            f"{SUBJECT} Migration. {FACT}": REFERENCE,
            f"{SUBJECT} Migration. {LATER}": unit_vector_at_angle(0.2),
            # For the cross-scope test below.
            "Foreign": unit_vector_at_angle(0.3),
            "Thing": unit_vector_at_angle(0.4),
            "Foreign uses Thing": unit_vector_at_angle(0.5),
            "Foreign Thing. Foreign uses Thing": unit_vector_at_angle(0.5),
        }
    )


def _seed(conn):
    return write_episode(
        conn,
        GROUP,
        "s1",
        [{"name": SUBJECT, "type": "person"}, {"name": "Migration", "type": "thing"}],
        [
            {
                "source": SUBJECT,
                "target": "Migration",
                "relation_type": "shipped",
                "confidence": "extracted",
                "fact": FACT,
            }
        ],
        None,
        _embedder(),
        assume_new=True,
    )


def _age_ids(conn):
    nodes = [
        str(r[0])
        for r in conn.execute(
            f"""SELECT n.id FROM {GRAPH}."Node" n
                 WHERE n.properties OPERATOR(ag_catalog.->>) '"group_id"'::ag_catalog.agtype
                       = %s""",
            (GROUP,),
        ).fetchall()
    ]
    edges = [
        str(r[0])
        for r in conn.execute(
            f"""SELECT e.id FROM {GRAPH}."FACT" e
                 WHERE e.properties OPERATOR(ag_catalog.->>) '"group_id"'::ag_catalog.agtype
                       = %s""",
            (GROUP,),
        ).fetchall()
    ]
    return nodes, edges


def _mirror_counts(conn):
    n = conn.execute(
        "SELECT count(*) FROM public.graph_node WHERE group_id = %s", (GROUP,)
    ).fetchone()[0]
    e = conn.execute(
        "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
    ).fetchone()[0]
    return n, e


def test_a_raw_age_write_still_leaves_the_mirror_behind(migrated_db):
    """Writing to AGE directly does NOT maintain the mirror, by design.

    `mirror.reconcile` is called by the write path, not by a trigger - AGE's
    Cypher writes do not fire triggers, which was verified directly, so there
    is no mechanism that could make this automatic. Anything that reaches the
    label tables without going through a reconcile diverges, and this pins
    that so the next person does not assume otherwise.
    """
    with connect(migrated_db) as conn:
        _seed(conn)
        before = _mirror_counts(conn)
        conn.execute(
            f"""SELECT * FROM cypher('{GRAPH}', $$
                CREATE (n:Node {{name: 'Smuggled', type: 'thing', group_id: '%s', aliases: []}})
                RETURN id(n)
            $$) AS (node_id agtype)""" % GROUP
        )
        assert _mirror_counts(conn) == before, (
            "a raw Cypher write is invisible to the mirror; if this ever changes, a trigger "
            "appeared and the reconcile calls may be redundant"
        )


def test_reconcile_copies_every_column_a_create_wrote(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes, edges = _age_ids(conn)
        mirror.reconcile(conn, GROUP, nodes=nodes, edges=edges)
        assert _mirror_counts(conn) == (2, 1)

        row = conn.execute(
            """SELECT fact, relation_type, confidence, t_invalid, agent_id IS NOT NULL
                 FROM public.graph_edge WHERE group_id = %s""",
            (GROUP,),
        ).fetchone()
        assert row[0] == FACT, row
        assert row[1] == "shipped"
        assert row[2] == "extracted"
        assert row[3] is None, "a live fact must have a NULL t_invalid, not a sentinel"

        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM public.graph_node WHERE group_id = %s", (GROUP,)
            ).fetchall()
        }
        assert names == {SUBJECT, "Migration"}, names


def test_reconcile_is_idempotent(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes, edges = _age_ids(conn)
        mirror.reconcile(conn, GROUP, nodes=nodes, edges=edges)
        mirror.reconcile(conn, GROUP, nodes=nodes, edges=edges)
        mirror.reconcile(conn, GROUP, nodes=nodes, edges=edges)
        assert _mirror_counts(conn) == (2, 1)


def test_reconcile_carries_a_change_across(migrated_db):
    """Supersession sets t_invalid in AGE; the mirror must follow."""
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes, edges = _age_ids(conn)
        mirror.reconcile(conn, GROUP, nodes=nodes, edges=edges)

        conn.execute(
            f"""SELECT * FROM cypher('{GRAPH}', $$
                MATCH ()-[e:FACT]->() WHERE id(e) = $eid
                SET e.t_invalid = 1234567
            $$, %s) AS (r agtype)""",
            (f'{{"eid": {int(edges[0])}}}',),
        )
        mirror.reconcile(conn, GROUP, edges=edges)

        got = conn.execute(
            "SELECT t_invalid FROM public.graph_edge WHERE edge_id = %s",
            (int(edges[0]),),
        ).fetchone()[0]
        assert got == 1234567, got


def test_reconcile_removes_what_age_no_longer_has(migrated_db):
    """The case a dual-write cannot serve: after the delete there is nothing
    left to copy, so only an id-keyed reconcile can notice."""
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes, edges = _age_ids(conn)
        mirror.reconcile(conn, GROUP, nodes=nodes, edges=edges)
        assert _mirror_counts(conn) == (2, 1)

        conn.execute(
            f"""DELETE FROM {GRAPH}."FACT" WHERE id = ANY(%s::text[]::ag_catalog.graphid[])""",
            (edges,),
        )
        mirror.reconcile(conn, GROUP, edges=edges)
        assert _mirror_counts(conn) == (2, 0)

        conn.execute(
            f"""DELETE FROM {GRAPH}."Node" WHERE id = ANY(%s::text[]::ag_catalog.graphid[])""",
            (nodes,),
        )
        mirror.reconcile(conn, GROUP, nodes=nodes)
        assert _mirror_counts(conn) == (0, 0)


def test_an_unknown_id_is_harmless(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        before = _mirror_counts(conn)
        mirror.reconcile(conn, GROUP, nodes=["999999999"], edges=["999999998"])
        assert _mirror_counts(conn) == before, "an id AGE never had must change nothing"


def test_it_works_with_no_search_path_set(migrated_db):
    """Every operator is schema-qualified, so a hostile search_path cannot
    break it. This project has shipped a missing `search_path` twice."""
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes, edges = _age_ids(conn)
        conn.execute("SET LOCAL search_path = pg_catalog")
        mirror.reconcile(conn, GROUP, nodes=nodes, edges=edges)
        conn.execute('SET LOCAL search_path = ag_catalog, "$user", public')
        assert _mirror_counts(conn) == (2, 1)


def test_write_episode_now_maintains_the_mirror_itself(migrated_db):
    """The point of all of this: no manual reconcile, no backfill.

    Before this, `test_a_write_leaves_the_mirror_empty_until_reconciled`
    described the shipped behaviour. It still does - it calls the write path
    through a seed that predates the wiring - but the real write path now
    leaves both halves in step on its own.
    """
    with connect(migrated_db) as conn:
        _seed(conn)
        assert _mirror_counts(conn) == (2, 1), (
            "write_episode must leave graph_node and graph_edge matching AGE without "
            "anybody calling reconcile afterwards"
        )
        nodes, edges = _age_ids(conn)
        assert len(nodes) == 2 and len(edges) == 1


def test_a_supersession_follows_through_the_write_path(migrated_db):
    """A retired fact must be retired in both halves.

    This is the divergence that turns a read accelerator into a wrong answer:
    the mirror keeps answering with a fact the store has already superseded.
    """
    with connect(migrated_db) as conn:
        _seed(conn)
        write_episode(
            conn,
            GROUP,
            "s2",
            [{"name": SUBJECT, "type": "person"}, {"name": "Migration", "type": "thing"}],
            [
                {
                    "source": SUBJECT,
                    "target": "Migration",
                    "relation_type": "shipped",
                    "confidence": "extracted",
                    "fact": LATER,
                }
            ],
            None,
            _embedder(),
            assume_new=True,
        )
        live = conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE group_id = %s AND t_invalid IS NULL",
            (GROUP,),
        ).fetchone()[0]
        retired = conn.execute(
            "SELECT count(*) FROM public.graph_edge "
            " WHERE group_id = %s AND t_invalid IS NOT NULL",
            (GROUP,),
        ).fetchone()[0]
        assert (live, retired) == (1, 1), (
            f"expected one live and one retired edge in the mirror, got {live} live "
            f"and {retired} retired"
        )


def test_an_id_from_another_scope_is_ignored(migrated_db):
    """Scoping is what stops a foreign id desynchronising somebody's epoch.

    Without the scope predicate a foreign id still lands under its true owner
    - the group_id is copied from AGE, never from the caller - so no row is
    corrupted. What happens instead is quieter: `reconcile` bumps THIS
    scope's epoch while the OTHER scope's mirror row moves, so that scope's
    CSR keeps passing `matches_source` over a mirror that changed underneath
    it. A stale read nobody can see.
    """
    other = "mirror-test-other"
    with connect(migrated_db) as conn:
        _seed(conn)
        write_episode(
            conn, other, "o1",
            [{"name": "Foreign", "type": "thing"}, {"name": "Thing", "type": "thing"}],
            [{"source": "Foreign", "target": "Thing", "relation_type": "uses",
              "confidence": "extracted", "fact": "Foreign uses Thing"}],
            None, _embedder(), assume_new=True,
        )
        foreign_edges = [
            str(r[0])
            for r in conn.execute(
                "SELECT edge_id FROM public.graph_edge WHERE group_id = %s", (other,)
            ).fetchall()
        ]
        assert foreign_edges, "the other scope wrote nothing"

        before_other = mirror.current_epoch(conn, other)
        before_mine = mirror.current_epoch(conn, GROUP)

        # Hand this scope an id it does not own.
        mirror.reconcile(conn, GROUP, edges=foreign_edges)

        # The foreign row is untouched and still belongs to its owner.
        owner = conn.execute(
            "SELECT group_id FROM public.graph_edge WHERE edge_id = %s",
            (int(foreign_edges[0]),),
        ).fetchone()[0]
        assert owner == other, f"a foreign row was re-owned as {owner!r}"

        # And the other scope's epoch did not move, so its CSR is still
        # correctly described by its own manifest.
        assert mirror.current_epoch(conn, other) == before_other
        assert mirror.current_epoch(conn, GROUP) > before_mine
