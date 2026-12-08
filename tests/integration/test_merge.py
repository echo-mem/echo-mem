"""Folding a confirmed duplicate back into one node.

The review queue could say "these two are the same entity" and nothing could
act on it, so a confirmed duplicate stayed two nodes and every later mention had
to pick between them. This is the missing half of `unmerge`.

The part that needs testing is not the graph edit. A merge repoints each
fact's endpoint with an UPDATE, so the edge id is stable and `fact_embedding`,
which is keyed by edge id, follows it for free. That is new: a Cypher
relationship's endpoints are not assignable, so through Apache AGE each fact
had to be recreated and the original deleted, and the vector carried across by
hand. Miss that and the fact still existed in the graph and silently stopped
being retrievable, which is worse than losing it outright. The invariant is
asserted here either way, because it is the invariant and not the mechanism
that matters.
"""

from __future__ import annotations

import pytest
from fake_embedder import REFERENCE, VectorEmbedder

from echo_memory.cli.merge import MergeError, merge
from echo_memory.infra.db import connect
from echo_memory.ingestion.resolution import _exact_match
from echo_memory.ingestion.write_episode import write_episode

GROUP = "user:ayush:shared"
OTHER = "user:someone-else:shared"
KEEP, DROP, THIRD = "ALB sharing", "warm-base ALB sharing", "Eigon planner"
KEEP_FACT = "every environment pays for its own ALB"
DROP_FACT = "the cause was ordering, not logic"
LINK_FACT = "the planner reads the hostname from env.URL"


def _embedder():
    return VectorEmbedder({
        KEEP: REFERENCE, DROP: REFERENCE, THIRD: REFERENCE,
        KEEP_FACT: REFERENCE, DROP_FACT: REFERENCE, LINK_FACT: REFERENCE,
    })


def _write(conn, group, source, target, fact, session="s1"):
    names = list(dict.fromkeys([source, target]))
    write_episode(
        conn, group, session,
        [{"name": n, "type": "thing"} for n in names],
        [{"source": source, "target": target, "relation_type": "is",
          "fact": fact, "confidence": "extracted"}],
        {n: {"resolved_to": "new"} for n in names},
        _embedder(), agent_id="claude-code", project="echo-mem",
    )


def _id(conn, group, name):
    row = conn.execute(
        """SELECT node_id::text FROM public.graph_node
            WHERE group_id = %s AND name = %s""",
        (group, name),
    ).fetchone()
    return row[0] if row else None


def _split_store(conn):
    """Two nodes that are one entity, one of them also linked to a third."""
    _write(conn, GROUP, KEEP, KEEP, KEEP_FACT)
    _write(conn, GROUP, DROP, DROP, DROP_FACT)
    _write(conn, GROUP, THIRD, DROP, LINK_FACT)
    return _id(conn, GROUP, KEEP), _id(conn, GROUP, DROP)


def _facts_on(conn, node_id):
    rows = conn.execute(
        """SELECT fact FROM public.graph_edge
            WHERE start_id = %s::bigint OR end_id = %s::bigint""",
        (node_id, node_id),
    ).fetchall()
    return {r[0] for r in rows}


def test_every_fact_follows_the_entity(migrated_db):
    with connect(migrated_db) as conn:
        keep, drop = _split_store(conn)

        result = merge(conn, GROUP, "s-merge", keep, drop)

        assert result["facts_moved"] == 2
        assert _facts_on(conn, keep) == {KEEP_FACT, DROP_FACT, LINK_FACT}
        assert _id(conn, GROUP, DROP) is None


def test_the_vectors_follow_the_facts(migrated_db):
    """The failure this is really guarding, and the one repointing removed. A
    recreated edge had a new id, and fact_embedding is keyed by edge id - leave
    it behind and the fact is in the graph, invisible to retrieval, with
    nothing to show anything is wrong. An UPDATE keeps the id, so holding this
    is now free; it is still asserted, because a later change to how a merge
    moves a fact would break it silently."""
    with connect(migrated_db) as conn:
        keep, drop = _split_store(conn)
        merge(conn, GROUP, "s-merge", keep, drop)

        orphaned = conn.execute(
            """SELECT count(*) FROM public.fact_embedding fe
                 WHERE NOT EXISTS (
                     SELECT 1 FROM public.graph_edge e
                      WHERE e.edge_id = fe.edge_id)"""
        ).fetchone()[0]
        assert orphaned == 0, "a vector was left pointing at a deleted edge"

        edges = conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]
        vectors = conn.execute(
            "SELECT count(*) FROM public.fact_embedding WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]
        assert edges == vectors == 3


def test_the_dropped_name_still_resolves_to_the_survivor(migrated_db):
    """Otherwise this is a deletion with extra steps: the next mention of the
    folded-in name would create the duplicate all over again."""
    with connect(migrated_db) as conn:
        keep, drop = _split_store(conn)
        merge(conn, GROUP, "s-merge", keep, drop)

        match = _exact_match(conn, GROUP, DROP)

    assert match is not None and match[0] == keep


def test_the_merge_is_in_the_audit_log(migrated_db):
    """One `entity_resolved` for the merge itself, plus one `fact_superseded`
    for each fact the merge retired.

    `_split_store` leaves KEEP->KEEP and DROP->DROP, which become the same
    (start, end, relation) tuple once DROP is folded in, so exactly one fact
    is retired by `graph_edge_active_uniq`. That retirement is a supersession
    and the log is the only place anybody would look for it: a merge that
    recorded only "entities merged" would leave a claim's disappearance
    unexplained in the record that exists to explain it.
    """
    with connect(migrated_db) as conn:
        keep, drop = _split_store(conn)
        merge(conn, GROUP, "s-merge", keep, drop)

        rows = dict(
            conn.execute(
                """SELECT mutation_type::text, summary FROM public.audit_entry
                    WHERE session_id = 's-merge'"""
            ).fetchall()
        )

    assert set(rows) == {"entity_resolved", "fact_superseded"}, rows
    assert DROP in rows["entity_resolved"] and KEEP in rows["entity_resolved"]
    assert DROP in rows["fact_superseded"] and KEEP in rows["fact_superseded"]


def test_a_retired_fact_keeps_its_text_in_the_audit_entry(migrated_db):
    """`before_fact`, because after the retirement the row still exists but
    `attestation._explain` and a human reading the log both want to know WHAT
    was retired, and an id alone does not say."""
    with connect(migrated_db) as conn:
        keep, drop = _split_store(conn)
        merge(conn, GROUP, "s-merge", keep, drop)

        before, edge_ids = conn.execute(
            """SELECT before_fact, affected_edge_ids FROM public.audit_entry
                WHERE session_id = 's-merge' AND mutation_type = 'fact_superseded'"""
        ).fetchone()
        retired = conn.execute(
            "SELECT t_invalid FROM public.graph_edge WHERE edge_id = %s",
            (edge_ids[0],),
        ).fetchone()[0]

    assert before, "the entry names no fact text"
    assert retired is not None, "the entry names a fact that is still live"


def test_a_node_cannot_be_merged_into_itself(migrated_db):
    with connect(migrated_db) as conn:
        keep, _ = _split_store(conn)
        with pytest.raises(MergeError):
            merge(conn, GROUP, "s-merge", keep, keep)


def test_another_scopes_node_is_refused(migrated_db):
    """Both ends. Merging across scopes would move one tenant's facts onto
    another's entity, which is the cross-tenant write with a different name."""
    with connect(migrated_db) as conn:
        keep, drop = _split_store(conn)
        _write(conn, OTHER, KEEP, KEEP, KEEP_FACT, session="s2")
        theirs = _id(conn, OTHER, KEEP)

        with pytest.raises(MergeError):
            merge(conn, GROUP, "s-merge", keep, theirs)
        with pytest.raises(MergeError):
            merge(conn, OTHER, "s-merge", theirs, drop)

        assert _facts_on(conn, theirs) == {KEEP_FACT}
        assert _id(conn, GROUP, DROP) is not None, "a refused merge deleted a node"


def test_facts_keep_their_provenance(migrated_db):
    """A repointed edge is the same fact. Losing who wrote it, when, or in what
    project would make a repair look like a rewrite. A merge used to rebuild
    the property map key by key, so this guarded against the rebuild dropping
    one; it now guards against the UPDATE touching anything but the
    endpoints."""
    with connect(migrated_db) as conn:
        keep, drop = _split_store(conn)
        merge(conn, GROUP, "s-merge", keep, drop)

        rows = conn.execute(
            """SELECT agent_id, project, provenance ->> 'session_id', confidence
                 FROM public.graph_edge
                WHERE group_id = %s AND fact = %s""",
            (GROUP, DROP_FACT),
        ).fetchone()

    assert list(rows) == ["claude-code", "echo-mem", "s1", "extracted"]
