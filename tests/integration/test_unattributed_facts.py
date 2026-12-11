"""A fact with no agent_id is a different failure from a fact that isn't there.

Thirty facts in the author's own store carry no `agent_id` key. They were
written by a long-lived MCP server process that imported this package before
`agent_id` existed on 2026-08-23 and kept running until 2026-09-03; Apache AGE,
which held the graph then, dropped a null-valued property at CREATE, so the key
was absent rather than null, which is why migration 0007's `WHERE e.agent_id =
'unknown'` never matched them. Those facts are rows in `graph_edge` now and
their missing writer is a SQL NULL in `agent_id`.

Until 2026-09-07 `record_recall_save` answered such a fact with "no fact <id>
in this scope - pass the fact_id from a query_memory result, not a remembered
one". The id HAD come from query_memory, so that advice cannot be followed:
the agent re-queries, gets the same id, and tries again.

These tests pin the three things that close it - the distinct read, the
actionable error, and the refusal to write another one."""

import pytest
from fake_embedder import REFERENCE, VectorEmbedder

from echo_memory import server
from echo_memory.infra.config import Config
from echo_memory.ingestion.write_episode import ValidationError, write_episode

FACT = "a fact whose writer was never recorded"


def _serve(migrated_db, agent_id="claude-code"):
    config = Config(
        user_id="ayush", agent_id=agent_id, database_url=migrated_db, project="echo-mem"
    )
    server.startup(config=config, embedder=VectorEmbedder({"probe": REFERENCE, FACT: REFERENCE}))
    return config


def _write_fact():
    result = server.write_episode(
        "shared", "session-1",
        [{"name": "probe", "type": "test"}],
        [{"source": "probe", "target": "probe", "relation_type": "is",
          "fact": FACT, "confidence": "extracted"}],
        entity_resolutions={"probe": {"resolved_to": "new"}},
    )
    return result["edges_created"][0]


def _strip_agent_id(conn, edge_id):
    """Reproduce what the stale server wrote: no writer recorded at all."""
    # `graph_edge.agent_id` is the one copy and `server._agent_of` reads it.
    # It is a nullable column, so a SQL NULL is the condition the absent AGE
    # key used to be - see `reattribute.agent_evidence`.
    conn.execute(
        "UPDATE public.graph_edge SET agent_id = NULL WHERE edge_id = %s::bigint",
        (edge_id,),
    )


def test_an_unattributed_fact_is_not_reported_as_missing(migrated_db):
    """The bug itself: a real fact answered as though the id were wrong."""
    _serve(migrated_db)
    edge_id = _write_fact()
    with server._state.pool.connection() as conn:
        _strip_agent_id(conn, edge_id)

    result = server.record_recall_save("shared", str(edge_id), "a note")

    assert "error" in result
    assert "no fact" not in result["error"], (
        "an existing fact must not be described as absent - the agent would "
        "re-query, get the same id back, and loop"
    )


def test_the_error_names_the_real_problem_and_a_way_out(migrated_db):
    _serve(migrated_db)
    edge_id = _write_fact()
    with server._state.pool.connection() as conn:
        _strip_agent_id(conn, edge_id)

    error = server.record_recall_save("shared", str(edge_id), "a note")["error"]

    assert "agent_id" in error
    assert "echo-memory init-db" in error, "the fix has to be named, not implied"
    assert "alembic" not in error, (
        "a pip install has no alembic.ini, so `alembic upgrade head` is not a "
        "command this user can run; see cli/initdb.py"
    )


def test_a_genuinely_absent_fact_still_says_so(migrated_db):
    """The other half: telling them apart must not blur the real 404."""
    _serve(migrated_db)
    error = server.record_recall_save("shared", "999999999999", "a note")["error"]
    assert "no fact" in error


def test_an_unattributed_fact_cannot_evidence_a_cross_tool_save(migrated_db):
    """The reason this matters. Left alone, written_by would be neither the
    reader's id nor UNKNOWN_AGENT, so `written_by != recalled_by` would hold
    and the gate would count a save nobody can substantiate."""
    _serve(migrated_db, agent_id="cursor")
    edge_id = _write_fact()
    with server._state.pool.connection() as conn:
        _strip_agent_id(conn, edge_id)

    result = server.record_recall_save("shared", str(edge_id), "a note")

    assert "error" in result
    assert not result.get("cross_tool"), "an unattributable fact must never count"


def test_writing_a_fact_without_an_agent_id_is_refused(migrated_db):
    """A null agent_id lands as a NULL column, which is exactly the state the
    stale server left thirty facts in, so nothing downstream would notice. The
    write has to fail where the value is lost."""
    config = _serve(migrated_db)
    with server._state.pool.connection() as conn:
        result = write_episode(
            conn, config.shared_group_id(), "session-2",
            [{"name": "probe", "type": "test"}],
            [{"source": "probe", "target": "probe", "relation_type": "is",
              "fact": FACT, "confidence": "extracted"}],
            {"probe": {"resolved_to": "new"}},
            server._state.embedder,
            project="echo-mem", agent_id=None,
        )
    assert "error" in result
    assert "agent_id" in result["error"]


def test_the_refusal_reaches_the_one_place_the_value_is_lost(migrated_db):
    """Defence in depth: the guard on the CREATE itself, not just the entry
    point, since a future caller could reach _create_edge another way."""
    from echo_memory.ingestion import write_episode as module

    _serve(migrated_db)
    with (
        server._state.pool.connection() as conn,
        pytest.raises(ValidationError, match="agent_id"),
    ):
        # Named, not positional. This call used to pass eleven values in a
        # row, and when 0049 inserted `t_created` between `t_valid` and the
        # embedder, the only thing that stopped every later value landing one
        # place to the left was that the count came out short.
        module._create_edge(
            conn,
            group_id="user:ayush:shared",
            source_id="1",
            target_id="2",
            fact={"relation_type": "is", "fact": FACT, "confidence": "extracted"},
            session_id="session-3",
            episode_id="episode-1",
            t_valid=0,
            t_created=0,
            embedder=server._state.embedder,
            project="echo-mem",
            agent_id="",
        )


def test_an_ambiguity_deferral_leaves_no_orphan_node(migrated_db):
    """A call that reports edges_created: [] must not have created a node.

    Writing five dugout facts on 2026-09-07 returned only ambiguous_entities,
    which reads as "nothing was written" - and left "ECS secret resolution at
    task startup" in the graph with no edges. Every fact using it was held back
    for ambiguity, so it had nothing to connect to, and nothing forces the
    caller to make the follow-up call that would have given it one."""
    from fake_embedder import unit_vector_at_angle

    near_a = unit_vector_at_angle(0.60)
    near_b = unit_vector_at_angle(0.58)
    # A THIRD dimension, not a wider angle in the same plane. unit_vector_at_angle
    # only moves within e1-e2, so two "far apart" angles there can still be very
    # similar to each other - 0.05 and 0.60 are 0.83 apart, which lands in the
    # ambiguous band and makes the bystander ambiguous too, quietly voiding the
    # test.
    apart = [0.0, 0.0, 1.0] + [0.0] * 381
    vectors = {
        "alpha one": near_a, "alpha two": near_b,
        "alpha one exists": near_a, "alpha two exists": near_b,
        # The mention sits close to both seeds and identical to neither, which
        # is the definition of ambiguous.
        "alpha": REFERENCE,
        "bystander": apart,
        "a fact held back by ambiguity": apart,
    }
    config = Config(
        user_id="ayush", agent_id="claude-code", database_url=migrated_db, project="echo-mem"
    )
    server.startup(config=config, embedder=VectorEmbedder(vectors))

    for name in ("alpha one", "alpha two"):
        server.write_episode(
            "shared", "seed",
            [{"name": name, "type": "test"}],
            [{"source": name, "target": name, "relation_type": "is",
              "fact": f"{name} exists", "confidence": "extracted"}],
            entity_resolutions={name: {"resolved_to": "new"}},
        )

    result = server.write_episode(
        "shared", "deferred",
        [{"name": "alpha", "type": "test"}, {"name": "bystander", "type": "test"}],
        [{"source": "alpha", "target": "bystander", "relation_type": "uses",
          "fact": "a fact held back by ambiguity", "confidence": "extracted"}],
    )

    assert result.get("ambiguous_entities"), result
    assert not result.get("edges_created")

    with server._state.pool.connection() as conn:
        rows = conn.execute(
            "SELECT node_id::text FROM public.graph_node WHERE name = 'bystander'"
        ).fetchall()

    assert rows == [], (
        "an entity used only by a held-back fact must not be created; it would "
        "be an orphan the caller was never told about"
    )
