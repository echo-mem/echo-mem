"""A declaration is on the record, and can be taken back by a person.

Two review findings about `declare_relation`, which is reachable from a
prompt and decides what every later write retires.

It left no record. The table row says who declared a relation, and only while
the row exists; nothing in the audit trail said a declaration had been made
at all, in a store whose audit trail is where a retired fact is explained.

It had no undo. `declare` refuses to flip a declaration, correctly, and that
was the whole of it: a relation wrongly declared single stayed single.

So both acts are audited, and `echo-memory relation revoke` returns a
relation to undeclared. The undo is a CLI command and not an MCP tool, and it
does not bring back facts already retired. Both of those are asserted here
rather than left to the documentation.
"""

from __future__ import annotations

import pytest
from hash_embedder import HashEmbedder

from echo_memory import erasure, server
from echo_memory.cli import relation as relation_cmd
from echo_memory.cli.main import build_parser
from echo_memory.graph import cardinality
from echo_memory.graph.cardinality import CardinalityError
from echo_memory.infra.config import Config
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "g-revoke"


def _employ(conn, employer, session, group=GROUP):
    result = write_episode(
        conn, group, session,
        [{"name": "Alice", "type": "person"}, {"name": employer, "type": "company"}],
        [{"source": "Alice", "target": employer, "relation_type": "employed_by",
          "fact": f"Alice works at {employer}", "confidence": "extracted"}],
        None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )
    assert result["stored"], result
    return result


def _audit(conn, kind, group=GROUP):
    return conn.execute(
        """SELECT session_id, summary, resolution_detail, writer_version
             FROM public.audit_entry
            WHERE group_id = %s AND mutation_type::text = %s
            ORDER BY id""",
        (group, kind),
    ).fetchall()


def _live(conn, group=GROUP):
    return sorted(
        r[0] for r in conn.execute(
            """SELECT fact FROM public.graph_edge
                WHERE group_id = %s AND t_invalid IS NULL""",
            (group,),
        ).fetchall()
    )


# The record.


def test_a_declaration_is_written_to_the_audit_trail(migrated_db):
    conn = connect(migrated_db)

    cardinality.declare(
        conn, GROUP, "employed_by", "single", "claude-code", session_id="sess-9"
    )

    (row,) = _audit(conn, "relation_declared")
    assert row[0] == "sess-9"
    assert "'employed_by'" in row[1] and "single-valued" in row[1]
    assert "'claude-code'" in row[2]
    assert row[3], "the row does not say which writer version made it"


def test_a_declaration_with_no_session_is_still_recorded(migrated_db):
    """The MCP tool has no session id to pass, and the column is NOT NULL."""
    conn = connect(migrated_db)

    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    (row,) = _audit(conn, "relation_declared")
    assert row[0] == cardinality.NO_SESSION


def test_a_repeat_and_a_refusal_write_no_audit_row(migrated_db):
    """A log of things that did not happen buries the one that did."""
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    cardinality.declare(conn, GROUP, "employed_by", "single", "cursor")
    with pytest.raises(CardinalityError):
        cardinality.declare(conn, GROUP, "employed_by", "multi", "cursor")

    assert len(_audit(conn, "relation_declared")) == 1


def test_the_audit_log_tool_returns_a_declaration(migrated_db):
    """The row has to come back through the surface an agent reads, not only
    sit in the table: `get_audit_log` decodes the enum, and a new label is
    exactly what a decoder written before it can choke on."""
    server.startup(
        config=Config(user_id="ayush", agent_id="claude-code", database_url=migrated_db),
        embedder=HashEmbedder(),
    )

    server.declare_relation("shared", "employed_by")

    kinds = [e["mutation_type"] for e in server.get_audit_log("shared")["entries"]]
    assert kinds == ["relation_declared"]


# The undo.


def test_revoking_returns_a_relation_to_undeclared(migrated_db):
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    _employ(conn, "Acme", "s1")

    result = cardinality.revoke(conn, GROUP, "employed_by", "ayush")
    after = _employ(conn, "Globex", "s2")

    assert result["revoked"] is True
    assert result["was"]["declared_by"] == "claude-code"
    assert cardinality.single_relations(conn, GROUP) == frozenset()
    assert after["superseded"] == [], "a write after the revoke still retired"
    assert _live(conn) == ["Alice works at Acme", "Alice works at Globex"]


def test_revoking_does_not_un_retire_what_was_already_retired(migrated_db):
    """The thing an operator reaching for revoke most wants, and does not
    get. The store cannot tell a value a wrong declaration retired from one
    a right declaration would have."""
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    _employ(conn, "Acme", "s1")
    _employ(conn, "Globex", "s2")
    assert _live(conn) == ["Alice works at Globex"], "precondition"

    cardinality.revoke(conn, GROUP, "employed_by", "ayush")

    assert _live(conn) == ["Alice works at Globex"], (
        "revoking brought a retired fact back to life"
    )


def test_a_revoke_is_audited_with_what_it_undid(migrated_db):
    """Once the row is deleted, this is the only record that the relation
    was ever declared."""
    conn = connect(migrated_db)
    declared = cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")

    cardinality.revoke(conn, GROUP, "employed_by", "ayush", session_id="sess-3")

    (row,) = _audit(conn, "relation_revoked")
    assert row[0] == "sess-3"
    assert "'employed_by'" in row[1] and "single-valued" in row[1]
    assert "'ayush'" in row[2] and "'claude-code'" in row[2]
    assert declared["declared_at"] in row[2]
    assert "stay retired" in row[2]


def test_revoking_something_undeclared_is_refused(migrated_db):
    conn = connect(migrated_db)

    with pytest.raises(CardinalityError, match="not declared"):
        cardinality.revoke(conn, GROUP, "employed_by", "ayush")

    assert _audit(conn, "relation_revoked") == []


def test_a_revoked_relation_can_be_declared_again(migrated_db):
    """Including the other way round, which is the only route from one value
    to the other: an operator's revoke, then a fresh declaration."""
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    cardinality.revoke(conn, GROUP, "employed_by", "ayush")

    again = cardinality.declare(conn, GROUP, "employed_by", "multi", "cursor")

    assert again["cardinality"] == "multi" and again["unchanged"] is False
    assert len(_audit(conn, "relation_declared")) == 2


def test_a_revoke_in_one_scope_leaves_another_alone(migrated_db):
    conn = connect(migrated_db)
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    cardinality.declare(conn, "g-other", "employed_by", "single", "claude-code")

    cardinality.revoke(conn, GROUP, "employed_by", "ayush")

    assert cardinality.single_relations(conn, "g-other") == {"employed_by"}


# The command, and where it is not.


def _cli(migrated_db, *argv):
    config = Config(user_id="ayush", agent_id="claude-code", database_url=migrated_db)
    args = build_parser().parse_args(["--scope", "shared", "relation", *argv])
    return config, args


def test_the_cli_revokes_and_says_what_it_did_not_undo(migrated_db, capsys):
    config, args = _cli(migrated_db, "revoke", "employed_by", "--by", "ayush")
    conn = connect(migrated_db)
    group = config.group_id("shared")
    cardinality.declare(conn, group, "employed_by", "single", "claude-code")
    _employ(conn, "Acme", "s1", group=group)
    _employ(conn, "Globex", "s2", group=group)

    code = relation_cmd.run(args, config, conn)

    out = capsys.readouterr().out
    assert code == 0
    assert "Revoked: 'employed_by' was single-valued" in out
    assert "1 fact(s) of this relation are retired and stay retired" in out
    assert cardinality.single_relations(conn, group) == frozenset()
    (row,) = _audit(conn, "relation_revoked", group=group)
    assert row[0] == "cli" and "'ayush'" in row[2]


def test_the_cli_reports_an_undeclared_relation_and_exits_non_zero(migrated_db, capsys):
    config, args = _cli(migrated_db, "revoke", "employed_by")

    code = relation_cmd.run(args, config, connect(migrated_db))

    assert code == 1
    assert "not declared" in capsys.readouterr().out


def test_the_cli_lists_declarations_with_what_they_have_retired(migrated_db, capsys):
    config, args = _cli(migrated_db, "list")
    conn = connect(migrated_db)
    group = config.group_id("shared")

    relation_cmd.run(args, config, conn)
    assert "No relation is declared" in capsys.readouterr().out

    cardinality.declare(conn, group, "employed_by", "single", "claude-code")
    _employ(conn, "Acme", "s1", group=group)
    _employ(conn, "Globex", "s2", group=group)
    relation_cmd.run(args, config, conn)

    out = capsys.readouterr().out
    assert "employed_by: single-valued, declared by claude-code" in out
    assert "1 retired fact(s)" in out


def test_no_tool_published_over_mcp_can_revoke_a_declaration():
    """`declare` refuses to flip a declaration because flipping changes what
    every later write retires. A tool that revoked would be that flip in two
    calls, from any text an agent reads. Read off the live registry, like
    the erasure guard, so this fails when somebody registers one."""
    published = {t.name for t in server.server._tool_manager.list_tools()}

    assert "declare_relation" in published, "precondition"
    reachable = {
        name for name in published
        if any(word in name for word in ("revoke", "undeclare", "redeclare"))
    }
    assert not reachable, f"a declaration can be undone over MCP: {sorted(reachable)}"


def test_a_whole_scope_erasure_redacts_the_declaration_audit_rows(migrated_db):
    """They name no edge and no node, so the redaction keyed on those never
    reached them, and their text carries the relation name and the agent."""
    conn = connect(migrated_db)
    _employ(conn, "Acme", "s1")
    cardinality.declare(conn, GROUP, "employed_by", "single", "claude-code")
    cardinality.revoke(conn, GROUP, "employed_by", "ayush")

    erasure.erase(conn, GROUP, erasure.plan(conn, GROUP, scope=True), requested_by="t")

    for kind in ("relation_declared", "relation_revoked"):
        (row,) = _audit(conn, kind)
        assert row[1] == erasure.REDACTED and row[2] is None
