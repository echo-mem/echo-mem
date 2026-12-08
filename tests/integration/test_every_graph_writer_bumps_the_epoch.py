"""Every command that changes the graph must move the scope's epoch.

Echo Graph cannot patch a stale CSR. One edge added since the build can join
two components and no post-filter invents a path, so `graph_reader` asks
`matches_source(current_epoch(...))` and falls back to SQL when the answer is
no. A writer that changes the tables without bumping does not make the reader
slow, it makes it WRONG: the segment still claims to match its source, and
the traversal answers from a graph that no longer exists.

The bump used to be structural. Every writer went through
`mirror.reconcile`, which bumped at the end, so a writer could not forget.
The writers now write `graph_node` and `graph_edge` directly and each calls
`bump_epoch` itself, which is strictly weaker - a writer added later has to
know this exists. This file is what replaces the guarantee.

It found one already: `erasure.erase` deleted from both tables and never
bumped, because it was the one writer that never went through `reconcile`.
A reader would have kept answering from a segment holding erased facts.

The test drives each command for real rather than asserting that the string
`bump_epoch` appears in a file. A grep would pass on a call behind a
condition that never fires, which is the shape of the defect above.
"""

from __future__ import annotations

import time

import pytest
from hash_embedder import HashEmbedder

from echo_memory import erasure
from echo_memory.cli.merge import merge
from echo_memory.cli.reattribute import reattribute
from echo_memory.cli.unmerge import unmerge
from echo_memory.graph import epoch as graph_epoch
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "epoch-guard"


def _write(conn, text, src, tgt, **kw):
    out = write_episode(
        conn, GROUP, kw.pop("session", "s1"),
        [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
        [{"source": src, "target": tgt, "relation_type": "uses",
          "fact": text, "confidence": "extracted"}],
        {}, HashEmbedder(), assume_new=kw.pop("assume_new", True), **kw,
    )
    return out


def _node(conn, name):
    return conn.execute(
        "SELECT node_id::text FROM public.graph_node WHERE group_id = %s AND name = %s",
        (GROUP, name),
    ).fetchone()[0]


def _seed(conn):
    _write(conn, "billing uses Razorpay", "billing", "Razorpay")
    _write(conn, "deploys use main", "deploys", "main")


def test_the_guard_can_tell_a_bump_from_no_bump(migrated_db):
    """A reading that never moves would make every case below vacuous."""
    with connect(migrated_db) as conn:
        before = graph_epoch.current_epoch(conn, GROUP)
        _seed(conn)
        after = graph_epoch.current_epoch(conn, GROUP)
        assert after > before, "writing two facts did not move the epoch"
        assert graph_epoch.current_epoch(conn, GROUP) == after, (
            "the epoch moved without anything writing"
        )


def test_writing_an_episode_bumps(migrated_db):
    with connect(migrated_db) as conn:
        before = graph_epoch.current_epoch(conn, GROUP)
        _write(conn, "alerts use Slack", "alerts", "Slack")
        assert graph_epoch.current_epoch(conn, GROUP) > before


def test_superseding_a_fact_bumps(migrated_db):
    with connect(migrated_db) as conn:
        _write(conn, "billing uses Razorpay", "billing", "Razorpay")
        before = graph_epoch.current_epoch(conn, GROUP)
        out = _write(
            conn, "billing uses Razorpay for UPI", "billing", "Razorpay",
            assume_new=False, session="s2",
        )
        assert out.get("superseded"), f"the fixture did not supersede: {out}"
        assert graph_epoch.current_epoch(conn, GROUP) > before


def test_merging_two_entities_bumps(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        keep, drop = _node(conn, "billing"), _node(conn, "deploys")
        before = graph_epoch.current_epoch(conn, GROUP)
        merge(conn, GROUP, "s-merge", keep, drop)
        assert graph_epoch.current_epoch(conn, GROUP) > before


def test_unmerging_an_alias_bumps(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        keep, drop = _node(conn, "billing"), _node(conn, "deploys")
        merge(conn, GROUP, "s-merge", keep, drop)
        before = graph_epoch.current_epoch(conn, GROUP)
        unmerge(conn, GROUP, "s-unmerge", keep, "deploys")
        assert graph_epoch.current_epoch(conn, GROUP) > before


def test_reattributing_a_session_bumps(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        before = graph_epoch.current_epoch(conn, GROUP)
        changed = reattribute(conn, GROUP, "s1", "another-project")
        assert changed, "the fixture reattributed nothing"
        assert graph_epoch.current_epoch(conn, GROUP) > before


def test_erasing_a_fact_bumps(migrated_db):
    """The case this file was written for, and the one that was missing."""
    with connect(migrated_db) as conn:
        _seed(conn)
        edge_id = conn.execute(
            "SELECT edge_id::text FROM public.graph_edge WHERE group_id = %s LIMIT 1",
            (GROUP,),
        ).fetchone()[0]
        plan = erasure.plan(conn, GROUP, fact=edge_id)
        before = graph_epoch.current_epoch(conn, GROUP)
        erasure.erase(conn, GROUP, plan, requested_by="ayush", reason="a test")
        assert graph_epoch.current_epoch(conn, GROUP) > before, (
            "an erasure left the epoch where it was, so a reader's CSR still "
            "claims to match a graph that no longer holds these facts"
        )


@pytest.mark.parametrize("scope_wide", [False, True])
def test_erasing_a_whole_scope_bumps(migrated_db, scope_wide):
    with connect(migrated_db) as conn:
        _seed(conn)
        plan = (
            erasure.plan(conn, GROUP, scope=True)
            if scope_wide
            else erasure.plan(conn, GROUP, entity="billing")
        )
        before = graph_epoch.current_epoch(conn, GROUP)
        erasure.erase(conn, GROUP, plan, requested_by="ayush", reason="a test")
        assert graph_epoch.current_epoch(conn, GROUP) > before


def test_an_epoch_is_per_scope(migrated_db):
    """A bump in one scope must not make another scope's segment look stale,
    and must not leave a changed scope looking fresh."""
    other = "epoch-guard-other"
    with connect(migrated_db) as conn:
        _seed(conn)
        mine_before = graph_epoch.current_epoch(conn, GROUP)
        theirs_before = graph_epoch.current_epoch(conn, other)
        write_episode(
            conn, other, "s1",
            [{"name": "x", "type": "thing"}, {"name": "y", "type": "thing"}],
            [{"source": "x", "target": "y", "relation_type": "uses",
              "fact": "x uses y", "confidence": "extracted"}],
            {}, HashEmbedder(), assume_new=True,
        )
        assert graph_epoch.current_epoch(conn, other) > theirs_before
        assert graph_epoch.current_epoch(conn, GROUP) == mine_before


def test_a_read_only_command_does_not_bump(migrated_db):
    """The other direction. An epoch that moved on a read would throw away
    every reader's segment for nothing, which is a performance bug rather
    than a correctness one - and so would never be noticed."""
    from echo_memory.cli.reattribute import sessions_by_project

    with connect(migrated_db) as conn:
        _seed(conn)
        before = graph_epoch.current_epoch(conn, GROUP)
        sessions_by_project(conn, GROUP)
        erasure.plan(conn, GROUP, entity="billing")
        _ = time.time
        assert graph_epoch.current_epoch(conn, GROUP) == before
