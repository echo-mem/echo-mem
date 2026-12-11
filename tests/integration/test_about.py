"""Retrieval can be asked for facts ABOUT an entity, not facts that resemble one.

The first customer to need this had no way to ask, so they retrieved by
resemblance and filtered on the fact TEXT at four call sites, word-boundary
matching names to drop facts that were real, well ranked, and about somebody
else. Their words for what that filter prevents: an adjacent but wrong entity
fact is "the same failure mode as hallucination, just laundered through a real
fact instead of an invented one".

Resemblance cannot express identity. A fact IS an edge between two nodes, so
"about X" is structural and exact, and no ranking improvement substitutes for
it.
"""

from __future__ import annotations

import pytest
from fake_embedder import REFERENCE, VectorEmbedder, unit_vector_at_angle

from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval.query_memory import query_memory

GROUP = "g1"

# Two teams whose facts read almost identically, which is the case that defeats
# ranking: the wrong one genuinely resembles the question.
SA_FACT = "the team collapsed chasing 280 in the second innings"
NZ_FACT = "the team collapsed chasing 275 in the second innings"
PAIR_FACT = "the two sides drew the series one all"


def _embedder():
    return VectorEmbedder({
        "SA": REFERENCE,
        "NZ": unit_vector_at_angle(0.05),
        "season": unit_vector_at_angle(0.1),
        "the series": unit_vector_at_angle(0.2),
        SA_FACT: REFERENCE,
        NZ_FACT: unit_vector_at_angle(0.02),
        PAIR_FACT: unit_vector_at_angle(0.3),
        # The query strings the tests below ask with. This embedder is a dict
        # lookup, so anything it has not been told about raises rather than
        # returning a plausible vector, which is the right behaviour for a test
        # double and the reason they are listed.
        "the sides met": unit_vector_at_angle(0.3),
        "met": unit_vector_at_angle(0.3),
        "collapsed": REFERENCE,
        "anything": unit_vector_at_angle(0.9),
    })


def _seed(conn, embedder):
    for src, tgt, fact in (
        ("SA", "season", SA_FACT),
        ("NZ", "season", NZ_FACT),
        ("SA", "NZ", PAIR_FACT),
    ):
        write_episode(
            conn, GROUP, "s1",
            [{"name": src, "type": "team"}, {"name": tgt, "type": "thing"}],
            [{"source": src, "target": tgt, "relation_type": "about",
              "fact": fact, "confidence": "extracted"}],
            {}, embedder, assume_new=True,
        )


def test_one_entity_returns_only_its_own_facts(migrated_db):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    unscoped = query_memory(conn, GROUP, SA_FACT, 10, embedder)["facts"]
    scoped = query_memory(conn, GROUP, SA_FACT, 10, embedder, about=["NZ"])["facts"]

    # Precondition: unscoped retrieval really does return the wrong team's fact,
    # otherwise this test proves nothing about scoping.
    assert any(f["fact"] == NZ_FACT for f in unscoped)
    assert any(f["fact"] == SA_FACT for f in unscoped)

    texts = {f["fact"] for f in scoped}
    assert SA_FACT not in texts, "a fact about SA alone reached an NZ scoped read"
    assert texts <= {NZ_FACT, PAIR_FACT}


def test_a_pair_returns_the_edge_between_them(migrated_db):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    facts = query_memory(
        conn, GROUP, "the sides met", 10, embedder, about=["SA", "NZ"]
    )["facts"]

    assert [f["fact"] for f in facts] == [PAIR_FACT]


def test_a_pair_is_direction_free(migrated_db):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    forward = query_memory(conn, GROUP, "met", 10, embedder, about=["SA", "NZ"])
    backward = query_memory(conn, GROUP, "met", 10, embedder, about=["NZ", "SA"])

    assert [f["fact"] for f in forward["facts"]] == [PAIR_FACT]
    assert [f["fact"] for f in backward["facts"]] == [PAIR_FACT]


def test_an_unknown_entity_is_empty_not_the_nearest_thing(migrated_db):
    """The contract the customer asked for. Returning something adjacent is the
    failure they were guarding against, so an unresolvable name answers with
    nothing rather than with the best resemblance."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    result = query_memory(conn, GROUP, SA_FACT, 10, embedder, about=["Australia"])

    assert result["facts"] == []
    assert result.get("scoped") is True


def test_a_pair_with_no_edge_between_them_is_empty(migrated_db):
    """Both names resolve and neither is a typo, and there is still no fact. That
    is real absence and it answers empty, not with each entity's own facts."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    facts = query_memory(
        conn, GROUP, "anything", 10, embedder, about=["NZ", "season"]
    )["facts"]
    assert [f["fact"] for f in facts] == [NZ_FACT]

    # season and SA share an edge, season and NZ share one, so pick a pair that
    # genuinely has none: SA paired with itself has no self edge.
    none = query_memory(conn, GROUP, "anything", 10, embedder, about=["SA", "SA"])
    assert none["facts"] == []


def test_matching_is_exact_not_substring(migrated_db):
    """"SA" must not match "season". Substring matching is the bug being fixed:
    a short entity name is a substring of longer unrelated words, which is how a
    team query returned a fact about a season."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    facts = query_memory(conn, GROUP, "collapsed", 10, embedder, about=["SA"])["facts"]

    # season's own facts are reachable only because season is an endpoint of
    # SA's edge, never because "SA" is inside the word "season".
    assert NZ_FACT not in {f["fact"] for f in facts}, (
        "NZ's fact reached an SA scoped read, so the name matched as a substring"
    )


def test_case_is_ignored(migrated_db):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    lower = query_memory(conn, GROUP, "met", 10, embedder, about=["sa", "nz"])
    assert [f["fact"] for f in lower["facts"]] == [PAIR_FACT]


def test_every_scoped_fact_still_carries_its_relevance_fields(migrated_db):
    """Scoping must not cost the fields a caller thresholds on."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    facts = query_memory(conn, GROUP, NZ_FACT, 10, embedder, about=["NZ"])["facts"]

    assert facts
    assert [f["rank"] for f in facts] == list(range(1, len(facts) + 1))
    for f in facts:
        assert f["score"] is not None
        assert f["matched"]


@pytest.mark.parametrize("bad", [[], ["a", "b", "c"], "SA", [""], [None]])
def test_a_malformed_about_is_refused_not_coerced(migrated_db, bad):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    result = query_memory(conn, GROUP, "anything", 10, embedder, about=bad)
    assert "error" in result, bad


def test_about_and_digest_are_two_spellings_of_one_answer(migrated_db):
    """This pair used to be refused, because the digest statement did not carry
    the filter and would have returned other entities' facts while the caller
    believed the answer was scoped. It carries the filter now, so the honest
    behaviour is to answer rather than to error.

    Asserted as an equality so the two spellings cannot drift apart. Two ways
    to ask one question is tolerable; two answers to it is not.
    """
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    with_digest = query_memory(
        conn, GROUP, None, 10, embedder, digest=True, about=["SA"]
    )
    without_query = query_memory(conn, GROUP, None, 10, embedder, about=["SA"])

    assert "error" not in with_digest
    assert [f["fact_id"] for f in with_digest["facts"]] == [
        f["fact_id"] for f in without_query["facts"]
    ]
    # Non-vacuity: an equality between two empty lists proves nothing.
    assert {f["fact"] for f in without_query["facts"]} == {SA_FACT, PAIR_FACT}


def test_scoping_honours_as_of(migrated_db):
    """The two features compose: facts about an entity, as the store stood then."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    past = query_memory(conn, GROUP, NZ_FACT, 10, embedder, about=["NZ"], as_of=1)
    assert past["facts"] == []


# `about` with no query: everything this scope holds about an entity.
#
# The shape a multi-user product most wants and the one that was missing. The
# hosted integration docs tell a support chatbot to encode its end user as an
# entity name and recall against it, which is how one memory keeps many users
# apart - and "give me this user's facts" could not be asked. The closest
# thing was inventing a query string broad enough to match everything, which
# is the fact-text workaround `about` exists to replace, with resemblance
# deciding which entity the answer was about.


def _retime(conn, pairs):
    """Give named facts distinct valid times, newest last in `pairs`.

    write_episode stamps t_valid to the second, so three facts written in one
    test tie on it and an order test would really be testing the edge_id
    tiebreak. Setting the column directly makes the ordering key the thing
    under test.
    """
    for instant, text in pairs:
        conn.execute(
            "UPDATE public.graph_edge SET t_valid = %s WHERE fact = %s",
            (instant, text),
        )
    conn.commit()


def test_about_with_no_query_returns_everything_about_that_entity(migrated_db):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    result = query_memory(conn, GROUP, None, 10, embedder, about=["SA"])

    assert "error" not in result
    assert {f["fact"] for f in result["facts"]} == {SA_FACT, PAIR_FACT}
    assert result["about"] == ["SA"]
    assert result["scoped"] is True


def test_a_listing_is_newest_first_and_says_so(migrated_db):
    """The order is part of the answer. A caller who cannot tell whether the
    order is defined has to assume it is not, and then sorts it themselves by
    a field that is absent here on purpose."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)
    _retime(conn, [(1000, PAIR_FACT), (2000, SA_FACT)])

    result = query_memory(conn, GROUP, None, 10, embedder, about=["SA"])

    assert [f["fact"] for f in result["facts"]] == [SA_FACT, PAIR_FACT]
    assert result["ordered_by"] == "recency"


def test_a_listing_carries_no_score_because_nothing_was_ranked(migrated_db):
    """A number that means nothing is worse than no number. Scoring these
    against an absent query would need a query, and there isn't one."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    result = query_memory(conn, GROUP, None, 10, embedder, about=["SA"])

    assert result["facts"]
    for fact in result["facts"]:
        assert "score" not in fact
        assert fact["fact"]
        assert fact["fact_id"]


def test_a_listing_honours_top_k(migrated_db):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)
    _retime(conn, [(1000, PAIR_FACT), (2000, SA_FACT)])

    result = query_memory(conn, GROUP, None, 1, embedder, about=["SA"])

    assert [f["fact"] for f in result["facts"]] == [SA_FACT]


def test_a_listing_honours_as_of(migrated_db):
    """Every other read can time travel, so this one can."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    past = query_memory(conn, GROUP, None, 10, embedder, about=["SA"], as_of=1)
    now = query_memory(conn, GROUP, None, 10, embedder, about=["SA"])

    assert past["facts"] == []
    assert now["facts"], "the as-of read proves nothing if the present is empty too"


def test_a_pair_with_no_query_returns_the_edge_between_them(migrated_db):
    """The two-name shape listed, not only the one-name shape."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    result = query_memory(conn, GROUP, None, 10, embedder, about=["SA", "NZ"])

    assert [f["fact"] for f in result["facts"]] == [PAIR_FACT]


def test_an_empty_query_with_no_about_is_still_refused(migrated_db):
    """The relaxation is `about` says which facts, not `anything goes`. Without
    this the test above would pass on a function that had stopped validating."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    for empty in (None, "", "   "):
        result = query_memory(conn, GROUP, empty, 10, embedder)
        assert "error" in result, empty


def test_lexical_only_with_no_query_is_refused(migrated_db):
    """Refused rather than ignored. lexical_only ranks by full text search and
    there is no text to search for, so silently taking the listing path would
    answer a different question than the caller asked."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    result = query_memory(
        conn, GROUP, None, 10, embedder, lexical_only=True, about=["SA"]
    )

    assert "error" in result


# An unknown name and a known name with nothing recorded are different facts
# about the store, and they answered identically until now.


def test_an_unknown_name_says_the_name_is_unknown(migrated_db):
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    result = query_memory(conn, GROUP, None, 10, embedder, about=["Australia"])

    assert result["facts"] == []
    assert "Australia" in result["note"]
    assert "named" in result["note"]


def test_a_known_pair_with_nothing_between_them_says_that_instead(migrated_db):
    """Both names resolve. The absence is real and the caller should not go
    looking for a typo."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)
    conn.execute("DELETE FROM public.graph_edge WHERE fact = %s", (PAIR_FACT,))
    conn.commit()

    result = query_memory(conn, GROUP, None, 10, embedder, about=["SA", "NZ"])

    assert result["facts"] == []
    assert "no live fact" in result["note"]
    assert "named" not in result["note"]


def test_the_two_empty_answers_do_not_read_the_same(migrated_db):
    """The point of the pair above, asserted as a difference rather than as two
    strings somebody could make identical by accident."""
    conn = connect(migrated_db)
    embedder = _embedder()
    _seed(conn, embedder)

    unknown = query_memory(conn, GROUP, None, 10, embedder, about=["Australia"])
    conn.execute("DELETE FROM public.graph_edge WHERE fact = %s", (PAIR_FACT,))
    conn.commit()
    empty = query_memory(conn, GROUP, None, 10, embedder, about=["SA", "NZ"])

    assert unknown["facts"] == empty["facts"] == []
    assert unknown["note"] != empty["note"]
