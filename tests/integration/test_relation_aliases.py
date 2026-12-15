"""Two relation names declared one slot, and what a write then retires (#301).

#298 measured that writers reuse a relation name for the same slot 0.190 of
the time, and that the correction - the write supersession exists for - is
the one that changes the name. A declaration of `single` keys on the name,
so it cannot see that correction. `alias_relation` lets a writer say two
names are one slot, and the key reads through it.

The first test is the defect, recorded with no alias, so the ones after it
are measured against what the engine does without this.
"""

from __future__ import annotations

import pytest
from hash_embedder import HashEmbedder

from echo_memory import erasure, server
from echo_memory.cli import relation as relation_cmd
from echo_memory.cli.main import build_parser
from echo_memory.cli.merge import merge
from echo_memory.graph import cardinality, relation_alias
from echo_memory.infra.config import Config
from echo_memory.infra.db import connect
from echo_memory.ingestion import relation_hint
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval.query_memory import query_memory

GROUP = "g-alias"
OLD, NEW = "stale_on", "now_current_on"


def _write(conn, target, relation, session, subject="Alice", group=GROUP, text=None):
    result = write_episode(
        conn, group, session,
        [{"name": subject, "type": "person"}, {"name": target, "type": "thing"}],
        [{"source": subject, "target": target, "relation_type": relation,
          "fact": text or f"{subject} {relation} {target}",
          "confidence": "extracted"}],
        None, HashEmbedder(), assume_new=True, agent_id="claude-code",
    )
    assert result["stored"], result
    return result


def _live(conn, group=GROUP):
    """(subject, relation, target) for every live fact, sorted."""
    rows = conn.execute(
        """SELECT s.name, e.relation_type, t.name
             FROM public.graph_edge e
             JOIN public.graph_node s ON s.node_id = e.start_id
             JOIN public.graph_node t ON t.node_id = e.end_id
            WHERE e.group_id = %s AND e.t_invalid IS NULL
            ORDER BY 1, 2, 3""",
        (group,),
    ).fetchall()
    return [tuple(r) for r in rows]


def _audit(conn, kind, group=GROUP):
    return conn.execute(
        """SELECT summary, resolution_detail
             FROM public.audit_entry
            WHERE group_id = %s AND mutation_type::text = %s
            ORDER BY id""",
        (group, kind),
    ).fetchall()


def _alias(conn, alias=NEW, canonical=OLD, group=GROUP):
    return relation_alias.declare(conn, group, alias, canonical, "claude-code")


def _single(conn, relation=OLD, group=GROUP):
    return cardinality.declare(conn, group, relation, "single", "claude-code")


def _aliases_in_table(conn, group=GROUP):
    return conn.execute(
        "SELECT alias, canonical FROM public.relation_alias WHERE group_id = %s ORDER BY alias",
        (group,),
    ).fetchall()


# The defect, and the fix.


def test_without_an_alias_a_correction_under_a_new_name_retires_nothing(migrated_db):
    """What #298 found, on a relation that IS declared single."""
    conn = connect(migrated_db)
    _single(conn)
    _write(conn, "v1", OLD, "s1")

    second = _write(conn, "v2", NEW, "s2")

    assert second["superseded"] == []
    assert _live(conn) == [("Alice", NEW, "v2"), ("Alice", OLD, "v1")]


def test_a_value_under_the_alias_retires_the_value_under_the_canonical(migrated_db):
    conn = connect(migrated_db)
    _single(conn)
    first = _write(conn, "v1", OLD, "s1")
    _alias(conn)

    second = _write(conn, "v2", NEW, "s2")

    assert [x["fact_id"] for x in second["superseded"]] == first["edges_created"]
    assert second["superseded"][0]["cardinality"] == "single"
    assert _live(conn) == [("Alice", NEW, "v2")], "and it keeps its own name"


def test_a_value_under_the_canonical_retires_the_value_under_the_alias(migrated_db):
    conn = connect(migrated_db)
    _single(conn)
    _alias(conn)
    first = _write(conn, "v1", NEW, "s1")

    second = _write(conn, "v2", OLD, "s2")

    assert [x["fact_id"] for x in second["superseded"]] == first["edges_created"]
    assert _live(conn) == [("Alice", OLD, "v2")]


def test_the_same_value_under_the_other_name_is_retired_too(migrated_db):
    """One live value per slot, whichever name holds it: Alice OLD v1 then
    Alice NEW v1 would otherwise leave the slot holding v1 twice."""
    conn = connect(migrated_db)
    _single(conn)
    _alias(conn)
    _write(conn, "v1", OLD, "s1")

    _write(conn, "v1", NEW, "s2", text="Alice is now current on v1")

    assert _live(conn) == [("Alice", NEW, "v1")]


def test_the_retirement_audit_names_the_canonical(migrated_db):
    conn = connect(migrated_db)
    _single(conn)
    _alias(conn)
    _write(conn, "v1", OLD, "s1")

    _write(conn, "v2", NEW, "s2")

    (row,) = _audit(conn, "fact_superseded")
    assert f"{NEW!r} is another name for {OLD!r}" in row[0]


def test_an_alias_of_an_undeclared_relation_changes_nothing_yet(migrated_db):
    """Undeclared is multi-valued, and an alias does not declare anything.
    It starts to matter when the canonical is declared single."""
    conn = connect(migrated_db)
    _alias(conn)
    _write(conn, "v1", OLD, "s1")

    second = _write(conn, "v2", NEW, "s2")

    assert second["superseded"] == []
    assert len(_live(conn)) == 2


def test_an_alias_is_per_scope(migrated_db):
    conn = connect(migrated_db)
    for group in (GROUP, "g-alias-other"):
        _single(conn, group=group)
        _write(conn, "v1", OLD, "s1", group=group)
    _alias(conn)

    _write(conn, "v2", NEW, "s2", group="g-alias-other")

    assert len(_live(conn, group="g-alias-other")) == 2


# Declaring.


def test_a_new_alias_is_audited_and_a_repeat_is_not(migrated_db):
    conn = connect(migrated_db)

    first = _alias(conn)
    again = _alias(conn)

    assert first["unchanged"] is False and again["unchanged"] is True
    assert first["canonical"] == OLD and first["declared_by"] == "claude-code"
    (row,) = _audit(conn, "relation_aliased")
    assert NEW in row[0] and OLD in row[0]


def test_a_conflicting_alias_is_refused_naming_the_existing_one(migrated_db):
    conn = connect(migrated_db)
    _alias(conn)

    with pytest.raises(relation_alias.ConflictingAlias) as refused:
        _alias(conn, canonical="other_name")

    assert f"another name for {OLD!r}" in str(refused.value)
    assert refused.value.existing["declared_by"] == "claude-code"
    assert _aliases_in_table(conn) == [(NEW, OLD)]
    assert len(_audit(conn, "relation_aliased")) == 1


def test_an_alias_of_an_alias_is_refused_and_names_the_canonical(migrated_db):
    conn = connect(migrated_db)
    _alias(conn)

    with pytest.raises(relation_alias.AliasError) as refused:
        _alias(conn, alias="third_name", canonical=NEW)

    assert f"Declare 'third_name' an alias of {OLD!r} instead" in str(refused.value)
    assert _aliases_in_table(conn) == [(NEW, OLD)]


def test_a_canonical_cannot_become_an_alias(migrated_db):
    conn = connect(migrated_db)
    _alias(conn)

    with pytest.raises(relation_alias.AliasError) as refused:
        _alias(conn, alias=OLD, canonical="third_name")

    assert "already the name other names point at" in str(refused.value)
    assert _aliases_in_table(conn) == [(NEW, OLD)]


@pytest.mark.parametrize("alias, canonical", [(OLD, OLD), ("", OLD), (NEW, " ")])
def test_a_malformed_alias_is_refused(migrated_db, alias, canonical):
    conn = connect(migrated_db)

    with pytest.raises(relation_alias.AliasError):
        relation_alias.declare(conn, GROUP, alias, canonical, "claude-code")

    assert _aliases_in_table(conn) == []


def test_an_alias_with_its_own_declaration_is_refused(migrated_db):
    """Its declaration would stop governing anything, without anybody
    deciding so."""
    conn = connect(migrated_db)
    _single(conn, relation=NEW)

    with pytest.raises(relation_alias.AliasError) as refused:
        _alias(conn)

    assert "declared single-valued in its own right" in str(refused.value)
    assert _aliases_in_table(conn) == []


def test_declaring_cardinality_on_an_alias_is_refused_naming_the_canonical(migrated_db):
    conn = connect(migrated_db)
    _alias(conn)

    with pytest.raises(cardinality.CardinalityError) as refused:
        _single(conn, relation=NEW)

    assert f"Declare {OLD!r} instead" in str(refused.value)
    assert cardinality.declarations(conn, GROUP) == []


def test_an_alias_over_two_live_values_of_a_single_slot_is_refused(migrated_db):
    """The refusal `declare` makes for `single` over such data, for the same
    reason: the alternative is choosing a survivor nobody asked for."""
    conn = connect(migrated_db)
    _single(conn)
    _write(conn, "v1", OLD, "s1")
    _write(conn, "v2", NEW, "s2")

    with pytest.raises(relation_alias.AliasLiveConflicts) as refused:
        _alias(conn)

    assert refused.value.n_subjects == 1
    assert [v["value"] for v in refused.value.conflicts[0]["values"]] == ["v1", "v2"]
    assert _aliases_in_table(conn) == []
    assert len(_live(conn)) == 2, "and nothing was retired"


def test_declaring_single_later_counts_values_under_its_aliases(migrated_db):
    conn = connect(migrated_db)
    _alias(conn)
    _write(conn, "v1", OLD, "s1")
    _write(conn, "v2", NEW, "s2")

    with pytest.raises(cardinality.LiveConflicts) as refused:
        _single(conn)

    assert refused.value.n_subjects == 1


# Undoing.


def test_revoking_an_alias_is_audited_and_returns_what_it_was(migrated_db):
    conn = connect(migrated_db)
    _alias(conn)

    result = relation_alias.revoke(conn, GROUP, NEW, "ayush")

    assert result["revoked"] is True and result["was"]["canonical"] == OLD
    assert _aliases_in_table(conn) == []
    (row,) = _audit(conn, "relation_unaliased")
    assert "revoked by 'ayush'" in row[1] and "declared by 'claude-code'" in row[1]


def test_revoking_retires_nothing_and_restores_nothing(migrated_db):
    """From then on a value under the old alias competes with nothing: it is
    an undeclared name of its own. The value it retired stays retired."""
    conn = connect(migrated_db)
    _single(conn)
    _alias(conn)
    _write(conn, "v1", OLD, "s1")
    _write(conn, "v2", NEW, "s2")
    before = _live(conn)

    relation_alias.revoke(conn, GROUP, NEW, "ayush")
    _write(conn, "v3", NEW, "s3")

    assert before == [("Alice", NEW, "v2")]
    assert _live(conn) == [("Alice", NEW, "v2"), ("Alice", NEW, "v3")]


def test_revoking_what_is_not_an_alias_is_refused(migrated_db):
    conn = connect(migrated_db)

    with pytest.raises(relation_alias.AliasError):
        relation_alias.revoke(conn, GROUP, NEW, "ayush")

    assert _audit(conn, "relation_unaliased") == []


def test_no_tool_published_over_mcp_can_revoke_an_alias():
    published = {t.name for t in server.server._tool_manager.list_tools()}

    assert "alias_relation" in published, "precondition"
    assert not {n for n in published if "unalias" in n or "revoke" in n}


def _cli(migrated_db, *argv):
    config = Config(user_id="ayush", agent_id="claude-code", database_url=migrated_db)
    args = build_parser().parse_args(["--scope", "shared", "relation", *argv])
    return config, args


def test_the_cli_lists_and_revokes_aliases(migrated_db, capsys):
    config, listing = _cli(migrated_db, "aliases")
    _, unalias = _cli(migrated_db, "unalias", NEW, "--by", "ayush")
    conn = connect(migrated_db)
    group = config.group_id("shared")

    relation_cmd.run(listing, config, conn)
    assert "No alias is declared" in capsys.readouterr().out

    _alias(conn, group=group)
    relation_cmd.run(listing, config, conn)
    assert f"{NEW} -> {OLD}, declared by claude-code" in capsys.readouterr().out

    assert relation_cmd.run(unalias, config, conn) == 0
    out = capsys.readouterr().out
    assert "own relation again" in out and "Not undone" in out
    assert _aliases_in_table(conn, group=group) == []
    assert relation_cmd.run(unalias, config, conn) == 1


# The readers that key on a slot.


@pytest.mark.parametrize("first, second", [(OLD, NEW), (NEW, OLD)])
def test_include_superseded_reads_through_the_alias(migrated_db, first, second):
    """Both ways round: the live value under the alias with its history under
    the canonical, and the reverse, which is a different branch of the join."""
    conn = connect(migrated_db)
    _single(conn)
    _alias(conn)
    _write(conn, "v1", first, "s1")
    _write(conn, "v2", second, "s2")

    result = query_memory(
        conn, GROUP, None, 10, HashEmbedder(), about=["Alice"],
        include_superseded=True,
    )

    (current,) = result["facts"]
    assert [h["value"] for h in current["superseded"]] == ["v1"]


def test_a_merge_leaves_one_live_value_per_slot(migrated_db):
    conn = connect(migrated_db)
    _single(conn)
    _alias(conn)
    _write(conn, "v1", OLD, "s1")
    _write(conn, "v2", NEW, "s2", subject="Alice Sharma")
    ids = dict(conn.execute(
        "SELECT name, node_id::text FROM public.graph_node WHERE group_id = %s",
        (GROUP,),
    ).fetchall())

    merge(conn, GROUP, "s-merge", ids["Alice"], ids["Alice Sharma"])

    assert len(_live(conn)) == 1


def test_a_name_aliased_to_one_the_subject_carries_gets_no_hint(migrated_db):
    conn = connect(migrated_db)
    _write(conn, "v1", OLD, "s1")
    _alias(conn)

    second = _write(conn, "v2", NEW, "s2")

    assert "relation_hints" not in second


def test_the_hint_names_the_tool_that_acts_on_it():
    assert "alias_relation" in relation_hint.GUIDANCE


# Erasure.


def test_a_whole_scope_erasure_removes_aliases_and_redacts_their_audit(migrated_db):
    conn = connect(migrated_db)
    _write(conn, "v1", OLD, "s1")
    _alias(conn)
    relation_alias.revoke(conn, GROUP, NEW, "ayush")
    _alias(conn)

    erasure.erase(conn, GROUP, erasure.plan(conn, GROUP, scope=True), requested_by="t")

    assert _aliases_in_table(conn) == []
    for kind in ("relation_aliased", "relation_unaliased"):
        rows = _audit(conn, kind)
        assert rows and all(r[0] == erasure.REDACTED and r[1] is None for r in rows)


def test_a_fact_erasure_leaves_aliases_governing_what_survives(migrated_db):
    conn = connect(migrated_db)
    _write(conn, "v1", OLD, "s1")
    _alias(conn)

    erasure.erase(
        conn, GROUP, erasure.plan(conn, GROUP, entity="Alice"), requested_by="t"
    )

    assert _aliases_in_table(conn) == [(NEW, OLD)]


# The tool.


def _server(migrated_db, agent_id="claude-code"):
    config = Config(user_id="ayush", agent_id=agent_id, database_url=migrated_db)
    server.startup(config=config, embedder=HashEmbedder())
    return server


def test_the_tool_declares_with_the_servers_agent_id(migrated_db):
    s = _server(migrated_db, agent_id="cursor")

    declared = s.alias_relation("shared", NEW, OLD)

    assert declared["declared"] is True and declared["declared_by"] == "cursor"


def test_the_tool_returns_refusals_as_data(migrated_db):
    s = _server(migrated_db)
    s.alias_relation("shared", NEW, OLD)

    conflicting = s.alias_relation("shared", NEW, "other_name")
    chained = s.alias_relation("shared", "third_name", NEW)

    assert conflicting["declared"] is False and conflicting["existing"]["canonical"] == OLD
    assert chained["declared"] is False and "error" in chained


def test_the_tool_returns_live_conflicts_as_data(migrated_db):
    s = _server(migrated_db)
    s.declare_relation("shared", OLD)
    for i, name in enumerate((OLD, NEW)):
        s.write_episode(
            "shared", f"s{i}",
            [{"name": "Alice", "type": "person"}, {"name": f"v{i}", "type": "thing"}],
            [{"source": "Alice", "target": f"v{i}", "relation_type": name,
              "fact": f"Alice {name} v{i}", "confidence": "extracted"}],
            assume_new=True,
        )

    refused = s.alias_relation("shared", NEW, OLD)

    assert refused["declared"] is False and refused["n_subjects"] == 1
    assert refused["conflicts"][0]["subject"] == "Alice"
