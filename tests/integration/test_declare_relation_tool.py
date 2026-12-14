"""`declare_relation` and `include_superseded`, as an agent reaches them.

The engine functions are tested where they live. These go through the tool
functions the MCP server registers, because that is the surface a client is
given and the two have parted company here before: a parameter the engine
honoured and the tool never passed on is a feature no agent can use, and
nothing about the engine's own tests can notice.

What matters at this layer is the shape of a refusal. A declaration that
cannot be made returns a dict, never raises, and says enough for the caller
to act without a second call.
"""

from __future__ import annotations

from hash_embedder import HashEmbedder

from echo_memory import server
from echo_memory.infra.config import Config


def _server(migrated_db, agent_id="claude-code"):
    config = Config(user_id="ayush", agent_id=agent_id, database_url=migrated_db)
    server.startup(config=config, embedder=HashEmbedder())
    return server


def _employ(s, employer, session="s1", person="Alice"):
    result = s.write_episode(
        "shared", session,
        [{"name": person, "type": "person"}, {"name": employer, "type": "company"}],
        [{"source": person, "target": employer, "relation_type": "employed_by",
          "fact": f"{person} works at {employer}", "confidence": "extracted"}],
        assume_new=True,
    )
    assert result["stored"], result
    return result


def test_declaring_then_writing_retires_the_old_value(migrated_db):
    s = _server(migrated_db)

    declared = s.declare_relation("shared", "employed_by")
    first = _employ(s, "Acme")
    second = _employ(s, "Globex", session="s2")

    assert declared["declared"] is True
    assert declared["cardinality"] == "single", "single is the default"
    assert declared["unchanged"] is False
    assert [x["fact_id"] for x in second["superseded"]] == first["edges_created"]
    current = s.query_memory("shared", about=["Alice"])
    assert [f["fact"] for f in current["facts"]] == ["Alice works at Globex"]


def test_the_declarer_is_the_servers_agent_id_not_a_parameter(migrated_db):
    s = _server(migrated_db, agent_id="cursor")

    declared = s.declare_relation("shared", "employed_by")

    assert declared["declared_by"] == "cursor"


def test_without_a_declaration_both_values_stay_live(migrated_db):
    """The defect in #256, which stays the behaviour of an undeclared
    relation on purpose."""
    s = _server(migrated_db)
    _employ(s, "Acme")

    second = _employ(s, "Globex", session="s2")

    assert second["superseded"] == []
    current = s.query_memory("shared", about=["Alice"])
    assert sorted(f["fact"] for f in current["facts"]) == [
        "Alice works at Acme", "Alice works at Globex",
    ]


def test_include_superseded_reaches_the_engine_through_the_tool(migrated_db):
    s = _server(migrated_db)
    s.declare_relation("shared", "employed_by")
    _employ(s, "Acme")
    _employ(s, "Globex", session="s2")

    plain = s.query_memory("shared", about=["Alice"])
    full = s.query_memory("shared", about=["Alice"], include_superseded=True)

    assert "superseded" not in plain["facts"][0]
    (retired,) = full["facts"][0]["superseded"]
    assert retired["fact"] == "Alice works at Acme"
    assert retired["value"] == "Acme"
    assert isinstance(retired["retired_at"], int) and retired["retired_on"]


def test_a_repeat_is_reported_as_unchanged(migrated_db):
    s = _server(migrated_db)
    s.declare_relation("shared", "employed_by", "single")

    again = s.declare_relation("shared", "employed_by", "single")

    assert again["declared"] is True and again["unchanged"] is True


def test_a_conflicting_declaration_is_a_refusal_that_names_the_existing_one(migrated_db):
    s = _server(migrated_db)
    s.declare_relation("shared", "employed_by", "multi")

    refused = s.declare_relation("shared", "employed_by", "single")

    assert refused["declared"] is False
    assert "already declared 'multi'" in refused["error"]
    assert refused["existing"]["cardinality"] == "multi"
    assert refused["existing"]["declared_by"] == "claude-code"


def test_single_over_conflicting_data_is_a_refusal_that_lists_it(migrated_db):
    s = _server(migrated_db)
    _employ(s, "Acme")
    _employ(s, "Globex", session="s2")

    refused = s.declare_relation("shared", "employed_by", "single")

    assert refused["declared"] is False
    assert refused["n_subjects"] == 1
    (conflict,) = refused["conflicts"]
    assert conflict["subject"] == "Alice"
    assert sorted(v["value"] for v in conflict["values"]) == ["Acme", "Globex"]
    assert "Alice" in refused["error"]
    # And it really did refuse: the next write still keeps both.
    third = _employ(s, "Initech", session="s3")
    assert third["superseded"] == []


def test_a_bad_cardinality_or_scope_is_an_error_dict_not_an_exception(migrated_db):
    s = _server(migrated_db)

    assert "error" in s.declare_relation("shared", "employed_by", "one")
    assert "error" in s.declare_relation("shared", "", "single")
    assert "error" in s.declare_relation("nowhere", "employed_by", "single")


def test_a_declaration_in_shared_does_not_reach_solo(migrated_db):
    s = _server(migrated_db)
    s.declare_relation("shared", "employed_by")

    for i, employer in enumerate(["Acme", "Globex"]):
        s.write_episode(
            "solo", f"s{i}",
            [{"name": "Alice", "type": "person"}, {"name": employer, "type": "company"}],
            [{"source": "Alice", "target": employer, "relation_type": "employed_by",
              "fact": f"Alice works at {employer}", "confidence": "extracted"}],
            assume_new=True,
        )

    current = s.query_memory("solo", about=["Alice"])
    assert len(current["facts"]) == 2
