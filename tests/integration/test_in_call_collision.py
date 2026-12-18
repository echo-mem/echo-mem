"""Two facts in one call with one identity: refused, not silently collapsed.

A fact's identity is (source, target, relation_type). Across calls, a second
fact with an existing identity is a correction and supersedes the first,
which is the rule. Inside one call there is no "later": a document loader
sending two passages that both `describes` one page meant both. Before #311
the loop retired the fact it had written a moment earlier, in the same
transaction, and returned `stored: true` with the loss visible only as a
`superseded` entry naming a fact the caller never saw stored.

`graph_edge_active_uniq` forbids two live edges with one identity, so both
cannot be kept. The call is refused before anything is written and the
error says how to make it storable.
"""

from __future__ import annotations

from fake_embedder import REFERENCE, VectorEmbedder

from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "g1"
ONE = "the pricing page lists three plans"
TWO = "the pricing page offers a 14 day trial"


def _embedder():
    return VectorEmbedder({ONE: REFERENCE, TWO: REFERENCE, "Site": REFERENCE,
                           "Pricing": REFERENCE, "Trial": REFERENCE,
                           "the Site": REFERENCE,
                           "a trial exists": REFERENCE})


def _fact(source, target, text, relation="describes"):
    return {"source": source, "target": target, "relation_type": relation,
            "confidence": "extracted", "fact": text}


def _edges(conn):
    return conn.execute(
        "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
    ).fetchone()[0]


ENTITIES = [{"name": "Site", "type": "site"}, {"name": "Pricing", "type": "page"}]


def test_two_texts_under_one_identity_are_refused_and_nothing_is_written(migrated_db):
    conn = connect(migrated_db)
    result = write_episode(
        conn, GROUP, "s1", ENTITIES,
        [_fact("Site", "Pricing", ONE), _fact("Site", "Pricing", TWO)],
        None, _embedder(), assume_new=True,
    )

    assert result["stored"] is False
    assert result["not_stored"] == "refused"
    assert result["retryable"] is False
    assert result["edges_created"] == [] and result["superseded"] == []
    assert _edges(conn) == 0
    error = result["error"]
    # Names both facts by position and says what the fix is.
    assert "facts[0]" in error and "facts[1]" in error
    assert "relation_type" in error and "target" in error


def test_an_identical_duplicate_in_one_call_is_a_restatement_not_a_refusal(migrated_db):
    conn = connect(migrated_db)
    result = write_episode(
        conn, GROUP, "s1", ENTITIES,
        [_fact("Site", "Pricing", ONE), _fact("Site", "Pricing", ONE)],
        None, _embedder(), assume_new=True,
    )

    assert result["stored"] is True
    assert len(result["edges_created"]) == 1
    assert result["superseded"] == []
    assert len(result["restated"]) == 1
    assert _edges(conn) == 1


def test_a_target_per_fact_stores_both(migrated_db):
    """The documented way to say two things about one subject in one call."""
    conn = connect(migrated_db)
    result = write_episode(
        conn, GROUP, "s1",
        ENTITIES + [{"name": "Trial", "type": "offer"}],
        [_fact("Site", "Pricing", ONE), _fact("Site", "Trial", TWO)],
        None, _embedder(), assume_new=True,
    )

    assert result["stored"] is True
    assert len(result["edges_created"]) == 2
    assert result["superseded"] == []
    assert _edges(conn) == 2


def test_across_calls_the_same_identity_still_supersedes(migrated_db):
    """The rule #311 narrows, not removes: a later call is a correction."""
    conn = connect(migrated_db)
    embedder = _embedder()
    write_episode(conn, GROUP, "s1", ENTITIES, [_fact("Site", "Pricing", ONE)],
                  None, embedder, assume_new=True)
    second = write_episode(conn, GROUP, "s2", ENTITIES,
                           [_fact("Site", "Pricing", TWO)], None, embedder)

    assert second["stored"] is True
    assert [s["replaced"] for s in second["superseded"]] == [ONE]


def test_two_names_resolved_onto_one_node_collide_too(migrated_db):
    """Validation sees names. Two names the caller resolved onto one node
    reach the same identity only after resolution, so the loop checks as
    well, and the transaction rolls back whole."""
    conn = connect(migrated_db)
    embedder = _embedder()
    first = write_episode(conn, GROUP, "s1", ENTITIES,
                          [_fact("Site", "Pricing", ONE)], None, embedder,
                          assume_new=True)
    assert first["stored"] is True
    site_id = conn.execute(
        "SELECT node_id FROM public.graph_node WHERE group_id = %s AND name = 'Site'",
        (GROUP,),
    ).fetchone()[0]
    before = _edges(conn)

    result = write_episode(
        conn, GROUP, "s2",
        ENTITIES + [{"name": "the Site", "type": "site"},
                    {"name": "Trial", "type": "offer"}],
        [_fact("Site", "Trial", "a trial exists"),
         _fact("the Site", "Trial", TWO)],
        {"the Site": {"resolved_to": str(site_id)}, "Trial": {"resolved_to": "new"}},
        embedder,
    )

    assert result["stored"] is False
    assert result["not_stored"] == "refused"
    assert "facts[0]" in result["error"] and "facts[1]" in result["error"]
    assert _edges(conn) == before, "the transaction must roll back whole"
