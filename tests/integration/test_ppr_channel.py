"""Facts near a named entity, ranked by Personalised PageRank.

The property under test is the one the path channel refuses on purpose. A
query naming one entity gets nothing from `paths`, because a chain needs
two ends. On `entity_single` the question is associative instead: what
else is near this one thing. So the tests that matter are:

  - one named entity fires, where the path channel declines
  - no named entity declines, before any walk
  - a component the seed cannot reach contributes nothing
  - the channel is off by default, and says which facts it found when on
"""

from __future__ import annotations

from hash_embedder import HashEmbedder

from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval import paths, ppr
from echo_memory.retrieval.query_memory import query_memory

GROUP = "g-ppr"


def _fact(conn, source, target, text, group=GROUP) -> str:
    result = write_episode(
        conn, group, f"ep-{text[:24]}",
        [{"name": source, "type": "thing"}, {"name": target, "type": "thing"}],
        [{"source": source, "target": target, "relation_type": "uses",
          "fact": text, "confidence": "extracted"}],
        None, HashEmbedder(), assume_new=True,
    )
    assert result["edges_created"], result
    return result["edges_created"][0]


def _chain(conn) -> dict[str, str]:
    """alpha -- the pool -- omega, plus a component the seed cannot reach."""
    return {
        "left": _fact(conn, "alpha", "the pool", "alpha borrows from the pool"),
        "right": _fact(conn, "the pool", "omega", "the pool pages omega on failure"),
        "far": _fact(conn, "gamma", "delta", "gamma signals delta elsewhere"),
    }


def test_one_named_entity_fires_where_the_path_channel_declines(migrated_db):
    with connect(migrated_db) as conn:
        ids = _chain(conn)
        got = ppr.candidates(conn, GROUP, "alpha", limit=50)
        path_got = paths.candidates(conn, GROUP, "alpha", limit=50)

    assert path_got == [], "precondition: the path channel declines one entity"
    assert ids["left"] in got, f"the seed's own fact was not ranked: {got}"
    assert got[0] == ids["left"], (
        f"a fact one step from the seed should outrank one two steps away: {got}"
    )


def test_nearer_facts_rank_before_farther_ones(migrated_db):
    with connect(migrated_db) as conn:
        ids = _chain(conn)
        got = ppr.candidates(conn, GROUP, "alpha", limit=50)

    assert got.index(ids["left"]) < got.index(ids["right"]), (
        f"the two-step fact outranked the seed's own fact: {got}"
    )


def test_a_query_naming_no_entity_gets_nothing(migrated_db):
    """The control. A prose-shaped query names no node in the scope, so
    there is no teleport set and no walk: returning the nearest component
    anyway would be the dilution failure under a new name."""
    with connect(migrated_db) as conn:
        _chain(conn)
        assert ppr.candidates(conn, GROUP, "something entirely else", limit=50) == []


def test_a_component_the_seed_cannot_reach_contributes_nothing(migrated_db):
    with connect(migrated_db) as conn:
        ids = _chain(conn)
        got = ppr.candidates(conn, GROUP, "alpha", limit=50)

    assert ids["far"] not in got, (
        f"a disconnected fact was ranked for a seed it cannot be near: {got}"
    )


def test_it_does_not_leave_the_scope(migrated_db):
    with connect(migrated_db) as conn:
        _chain(conn)
        other = _fact(
            conn, "alpha", "the pool",
            "the other tenant's alpha borrows from their pool",
            group="g-ppr-other",
        )
        got = ppr.candidates(conn, GROUP, "alpha", limit=50)

    assert other not in got


def test_a_superseded_fact_is_not_ranked(migrated_db):
    """`as_of` is honoured by the bulk pull, so supersession ends the old
    fact's candidacy exactly as it ends it on the content channels."""
    with connect(migrated_db) as conn:
        ids = _chain(conn)
        assert ids["left"] in ppr.candidates(conn, GROUP, "alpha", limit=50)

        write_episode(
            conn, GROUP, "ep-supersede",
            [{"name": "alpha", "type": "thing"}, {"name": "the pool", "type": "thing"}],
            [{"source": "alpha", "target": "the pool", "relation_type": "uses",
              "fact": "alpha no longer borrows from the pool at all",
              "confidence": "extracted"}],
            None, HashEmbedder(), assume_new=True,
        )
        after = ppr.candidates(conn, GROUP, "alpha", limit=50)

    assert ids["left"] not in after


def test_the_channel_is_off_by_default(migrated_db, monkeypatch):
    """The default itself, pinned like USE_PATHS in test_path_channel.

    Every other test here passes use_ppr explicitly, which leaves the
    shipped behaviour untested: flipping ECHO_MEMORY_PPR on would change
    every answer in every existing store and pass them all. This channel
    has not measured positive against the hop's -0.099 on entity_single,
    so off is the decision and this assertion is what forces it to be
    remade deliberately, alongside the measurement.
    """
    import echo_memory.retrieval.query_memory as qm

    assert qm.USE_PPR is False, (
        "ECHO_MEMORY_PPR no longer defaults off. That is a product decision, "
        "not a tidy-up: nothing has measured this channel against the "
        "-0.099 bar on entity_single yet. Change this assertion only "
        "alongside the measurement that justifies it."
    )

    with connect(migrated_db) as conn:
        _chain(conn)
        default = query_memory(conn, GROUP, "alpha", 10, HashEmbedder())
        on = query_memory(conn, GROUP, "alpha", 10, HashEmbedder(), use_ppr=True)

    def by_ppr(response):
        return {
            str(f["fact_id"]) for f in response["facts"]
            if "ppr" in (f.get("matched") or [])
        }

    assert by_ppr(default) == set(), "ppr facts labelled with the channel off"
    assert by_ppr(on), "the channel ran and labelled nothing: matched is broken"

    monkeypatch.setenv("ECHO_MEMORY_PPR", "1")
    import importlib

    reloaded = importlib.reload(qm)
    try:
        assert reloaded.USE_PPR is True, (
            "ECHO_MEMORY_PPR=1 no longer enables the channel"
        )
    finally:
        monkeypatch.delenv("ECHO_MEMORY_PPR", raising=False)
        importlib.reload(qm)


def test_the_channel_is_reachable_end_to_end(migrated_db):
    """use_ppr has to reach the walk, and the facts it found have to say so
    in `matched`, with rank and score attached like every other channel."""
    with connect(migrated_db) as conn:
        ids = _chain(conn)
        off = query_memory(conn, GROUP, "alpha", 10, HashEmbedder(), use_ppr=False)
        on = query_memory(conn, GROUP, "alpha", 10, HashEmbedder(), use_ppr=True)

    def by_ppr(response):
        return {
            str(f["fact_id"]): f for f in response["facts"]
            if "ppr" in (f.get("matched") or [])
        }

    found = by_ppr(on)
    assert ids["left"] in found, f"ppr reached the wrong facts: {found}"
    assert by_ppr(off) == {}
    for fact in found.values():
        assert fact["rank"] is not None, fact
        assert fact["score"] is not None, fact


def test_a_zero_weight_removes_the_channels_influence(migrated_db):
    """The weight has to reach the PPR list and no other: at weight zero
    the answer is the answer with the channel off, whatever the walk found.

    Chosen over weakening this assertion to "scores unchanged": a zero
    weight is how the ablation asks for the channel off (the limiting case
    of the 0.5/2.0 rows), and a fact only the PPR list found must not enter
    the answer at score 0.0 just because the content channels returned
    fewer than top_k facts. `reciprocal_rank_fusion` therefore drops a
    zero-weight list entirely (see fusion.py and test_fusion.py), and this
    channel must not claim credit in `matched` for a list that contributed
    nothing.
    """
    with connect(migrated_db) as conn:
        _chain(conn)
        off = query_memory(conn, GROUP, "alpha", 10, HashEmbedder(), use_ppr=False)
        weighted = query_memory(
            conn, GROUP, "alpha", 10, HashEmbedder(),
            use_ppr=True, ppr_weight=0.0,
        )

    def order(r):
        return [str(f["fact_id"]) for f in r["facts"]]

    assert order(weighted) == order(off), (
        "a zero PPR weight changed the answer, so the weight is not "
        "reaching the PPR list"
    )
    assert all(
        "ppr" not in (f.get("matched") or []) for f in weighted["facts"]
    ), "a zero-weight PPR list was credited in matched despite contributing nothing"
