"""The reader and the scorer, which are the two places a benchmark lies.

Named apart from the integration file beside it on purpose. Two test modules
sharing a basename across two directories with no `__init__.py` collect fine one
directory at a time and fail on the whole tree, which is how CI runs it.

A published-benchmark harness is only worth having if its numbers can be
trusted, and the ways it can flatter itself are all here rather than in the
database: dropping questions it cannot answer, counting a near miss as a hit,
averaging a metric over the rows that happened to have it, or reading a prefix
of a type-ordered file and calling it a sample.

The fixtures are synthetic files in the two real schemas. They exist so this
suite needs neither a 2.8MB download nor a 278MB one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from echo_memory.eval.external import (
    DATASET_URLS,
    DATASETS,
    EMBED_WINDOW,
    KS,
    MAX_FACT,
    PREFIXES,
    Question,
    Run,
    chunks,
    content_words,
    load_locomo,
    load_longmemeval,
    means,
    render,
    report,
    run_backend,
    score_question,
    source_turns,
)
from echo_memory.ingestion.write_episode import MAX_STRING_LEN

FIXTURES = Path(__file__).parent.parent / "fixtures"
LOCOMO = str(FIXTURES / "locomo_fixture.json")
LONGMEMEVAL = str(FIXTURES / "longmemeval_fixture.json")


def _fact(key: str, text: str = "something was said") -> dict:
    return {"fact": text, "provenance": {"project": key}}


# --- reading the corpora -------------------------------------------------


def test_locomo_turns_carry_their_dia_id_and_session():
    instance = next(load_locomo(LOCOMO))

    # Prefixed by the dataset file's digest, so two files cannot share a
    # scope. The instance's own id is still in there and still readable.
    assert instance.group_id.startswith("locomo:")
    assert instance.group_id.endswith("-fixture-conv-1")
    assert len(instance.turns) == 12
    assert instance.turns[0].key == "D1:1"
    assert instance.sessions["D2:3"] == "D2"


def test_locomo_dates_reach_the_fact_text():
    """A third of these benchmarks is temporal. A store that never recorded
    when something was said cannot answer those at any k."""
    turn = next(load_locomo(LOCOMO)).turns[0]

    assert turn.fact.startswith("Ada said on 3 May 2024:")


def test_a_locomo_question_citing_no_turn_is_dropped_not_counted():
    """Four of the real 1,986 cite nothing. Scoring them as misses would
    quietly deflate every number in the table."""
    questions = next(load_locomo(LOCOMO)).questions

    assert len(questions) == 4
    assert all(q.gold_turns for q in questions)


def test_an_adversarial_question_is_still_scored_for_retrieval():
    """It carries `adversarial_answer` instead of `answer`, because the right
    reply is that the transcript does not say. That is a QA property; the cited
    turn still either came back or did not."""
    adversarial = [
        q for q in next(load_locomo(LOCOMO)).questions if q.category == "adversarial"
    ]

    assert len(adversarial) == 1
    assert adversarial[0].gold_turns == {"D1:4"}
    assert adversarial[0].answer == ""


def test_locomo_refuses_per_type_rather_than_ignoring_it():
    """Every LoCoMo conversation carries all five categories, so there is no
    per-type prefix to take. A flag that silently did nothing would be read as
    one that worked."""
    with pytest.raises(ValueError, match="LongMemEval flag"):
        next(load_locomo(LOCOMO, per_type=2))


def test_longmemeval_gold_turns_come_from_has_answer():
    instances = list(load_longmemeval(LONGMEMEVAL))

    first = instances[0]
    assert first.group_id.startswith("lme:")
    assert first.group_id.endswith("-fixture-single-session-user")
    assert first.questions[0].gold_turns == {"fixture_answer_1#0"}
    assert first.questions[0].gold_sessions == {"fixture_answer_1"}


def test_longmemeval_per_type_takes_one_of_each_not_a_prefix():
    """The real file is ordered by question type: its first 70 instances are
    all single-session-user, one of the easiest categories. A prefix is a
    sample of one category, which is why `--limit` is for smoke tests and
    `--per-type` is for results."""
    taken = list(load_longmemeval(LONGMEMEVAL, per_type=1))

    assert [i.questions[0].category for i in taken] == [
        "single-session-user", "temporal-reasoning", "knowledge-update",
    ]


def test_a_long_turn_becomes_several_facts_under_one_gold_key():
    """The split is what stops write_episode refusing it. Scoring has to stay
    whole across the pieces, so every piece keeps the turn's key and each gets
    its own node."""
    handover = list(load_longmemeval(LONGMEMEVAL))[2]

    pieces = [t for t in handover.turns if t.key == "fixture_answer_3#0"]
    assert len(pieces) > 1
    assert all(len(p.text) <= MAX_FACT for p in pieces)
    assert len({p.node for p in pieces}) == len(pieces)


def test_every_dataset_has_a_scope_prefix_and_somewhere_to_get_it():
    """The resume check and the scratch-database guard key off the prefix; the
    URL is what a missing path prints instead of a FileNotFoundError."""
    assert set(PREFIXES) == set(DATASETS) == set(DATASET_URLS)


# --- splitting a turn the store would refuse ------------------------------


def test_short_text_is_left_alone():
    assert chunks("a single short turn") == ["a single short turn"]


def test_no_piece_can_be_refused_by_write_episode():
    """The prefix ("the assistant said on <date>: ") is added after chunking,
    so the budget has to leave room for it."""
    pieces = chunks("word " * 4_000)

    assert len(pieces) > 1
    assert all(len(p) <= MAX_FACT for p in pieces)
    assert MAX_FACT < MAX_STRING_LEN


def test_nothing_is_lost_in_the_split():
    text = "\n\n".join(f"Paragraph {i}. " + "filler " * 200 for i in range(12))

    rejoined = " ".join(chunks(text)).split()

    assert rejoined == text.split()


def test_it_prefers_a_paragraph_or_sentence_boundary():
    """A chunk that stops mid word is still retrievable and still unreadable.
    Cutting at a boundary costs nothing when one is nearby."""
    text = ("First part. " * 200) + "\n\n" + ("Second part. " * 200)

    assert chunks(text)[0].endswith(".")


def test_a_boundary_too_far_back_is_ignored():
    """Falling back to a hard cut matters: one long line with a full stop at
    character 3 must not produce a 3 character chunk and loop."""
    pieces = chunks("ab. " + "x" * 8_000)

    assert all(len(p) <= EMBED_WINDOW for p in pieces)
    assert len(pieces) == 8


def test_a_chunk_never_ends_mid_word():
    """Cutting at the window edge leaves half a token in each chunk, and half
    a word is one neither the embedder nor BM25 can match. Latent while the
    window was 3,500 characters and the fixtures had boundaries; the moment it
    shrank to the embedding limit it started landing inside words."""
    text = " ".join("filler" for _ in range(400))

    pieces = chunks(text)

    assert " ".join(pieces).split() == text.split()
    for piece in pieces:
        assert piece.split()[0] == "filler" and piece.split()[-1] == "filler"


# --- scoring one question -------------------------------------------------


QUESTION = Question(
    question_id="q1", question="what did Ada adopt?", category="single hop",
    gold_turns=frozenset({"D1:3", "D2:2"}), gold_sessions=frozenset({"D1", "D2"}),
    answer="a three legged tortoise",
)
SESSIONS = {"D1:1": "D1", "D1:3": "D1", "D2:2": "D2", "D2:9": "D2"}


def test_a_hit_at_rank_two_is_reciprocal_rank_one_half():
    row = score_question(QUESTION, [_fact("D1:1"), _fact("D1:3")], SESSIONS)

    assert row["rr"] == 0.5
    assert row["recall@5"] == 0.5
    assert row["hit@5"] == 1.0


def test_a_hit_outside_k_is_a_miss_at_that_k():
    returned = [_fact(f"filler-{i}") for i in range(9)] + [_fact("D1:3")]

    row = score_question(QUESTION, returned, SESSIONS)

    assert row["recall@5"] == 0.0
    assert row["hit@5"] == 0.0
    assert row["recall@10"] == 0.5
    assert row["rr"] == 0.1


def test_a_question_nothing_answered_is_scored_zero_not_skipped():
    row = score_question(QUESTION, [_fact("D2:9")], SESSIONS)

    assert row["rr"] == 0.0
    assert all(row[f"recall@{k}"] == 0.0 for k in KS)


def test_session_recall_uses_the_map_rather_than_the_key_shape():
    """A returned key the instance never wrote matches no gold session, rather
    than being guessed at by splitting the string. Two datasets spell the
    turn-to-session relationship differently and one copy of that derivation is
    enough: the last time a reader re-derived an id, it went blind twice."""
    row = score_question(QUESTION, [_fact("D1:3")], SESSIONS)
    unknown = score_question(QUESTION, [_fact("D9:9#0")], SESSIONS)

    assert row["session@5"] == 0.5
    assert unknown["session@5"] == 0.0


def test_the_answer_metric_reads_the_returned_text_not_the_key():
    row = score_question(
        QUESTION,
        [_fact("D1:3", "Ada said: I adopted a three legged tortoise called Mortimer")],
        SESSIONS,
    )

    assert row["answer_scoreable"] is True
    assert row["answer_words@5"] == 1.0


def test_a_one_word_gold_answer_is_excluded_from_the_answer_metric():
    """"yes" or "2022" appears somewhere in ten facts by chance, and a metric
    that counted those would drift upwards with k for no reason."""
    trivial = Question(
        question_id="q2", question="did Ada adopt anything?", category="temporal",
        gold_turns=frozenset({"D1:3"}), gold_sessions=frozenset({"D1"}), answer="yes",
    )

    row = score_question(trivial, [_fact("D1:3", "Ada said: yes")], SESSIONS)

    assert row["answer_scoreable"] is False
    assert "answer_words@5" not in row


def test_stopwords_do_not_count_as_answer_words():
    assert content_words("the of and it") == set()
    assert content_words("Business Administration") == {"business", "administration"}


# --- averaging, and what the report promises ------------------------------


def test_the_answer_metric_averages_over_its_own_subset():
    """Averaging it over every row would divide by questions that supply no
    gold answer, which reads as a failure to answer them."""
    scoreable = score_question(
        QUESTION, [_fact("D1:3", "a three legged tortoise")], SESSIONS
    )
    not_scoreable = score_question(
        Question("q3", "?", "temporal", frozenset({"D1:3"}), frozenset({"D1"}), "yes"),
        [_fact("D1:3", "yes")], SESSIONS,
    )

    stats = means([scoreable, not_scoreable])

    assert stats["n"] == 2
    assert stats["answer_scoreable"] == 1
    assert stats["answer_words@5"] == 1.0


def test_the_report_says_accuracy_is_absent_and_why():
    """Both benchmarks publish model-judged QA accuracy. This harness calls no
    model, so the field is null with its reason beside it rather than filled
    with a retrieval number wearing accuracy's name."""
    out = Run(dataset="locomo", path=LOCOMO, top_k=30)
    out.rows.append(score_question(QUESTION, [_fact("D1:3")], SESSIONS))

    payload = json.loads(json.dumps(report(out)))

    assert payload["accuracy"] is None
    assert "no model" in payload["accuracy_unavailable_because"]
    assert payload["measures"] == "retrieval"
    assert payload["overall"]["n"] == 1
    # One of the question's two cited turns came back, so half of them did.
    assert payload["by_category"]["single hop"]["recall@30"] == 0.5


# --- every cited turn, or the question is not answerable -------------------


THREE = Question(
    question_id="q-three", question="where has Ada lived?", category="multi hop",
    gold_turns=frozenset({"D1:3", "D2:2", "D2:9"}),
    gold_sessions=frozenset({"D1", "D2"}),
    answer="Lisbon, then Turin, then Leeds",
)


def test_two_of_three_cited_turns_is_two_thirds_recall_and_no_full_recall():
    """The case the metric exists for. recall@k pays out for part of the
    evidence, and a question that needs three turns cannot be answered from
    two. Measured on LoCoMo multihop on 2026-12-12: recall@10 0.361, every
    cited turn present for 0.142."""
    row = score_question(THREE, [_fact("D1:3"), _fact("D1:1"), _fact("D2:2")], SESSIONS)

    assert row["recall@5"] == pytest.approx(2 / 3)
    assert row["hit@5"] == 1.0
    assert row["full_recall@5"] == 0.0


def test_all_three_cited_turns_is_full_recall():
    row = score_question(THREE, [_fact("D2:9"), _fact("D1:3"), _fact("D2:2")], SESSIONS)

    assert row["recall@5"] == 1.0
    assert row["full_recall@5"] == 1.0


def test_full_recall_is_read_at_k_not_over_everything_returned():
    """The third turn is at rank 7. It is there at 10 and it is not there at
    5, and a metric computed over the whole returned list would say 1.0 at
    both."""
    returned = (
        [_fact("D1:3"), _fact("D2:2")]
        + [_fact(f"filler-{i}") for i in range(4)]
        + [_fact("D2:9")]
    )

    row = score_question(THREE, returned, SESSIONS)

    assert row["full_recall@5"] == 0.0
    assert row["full_recall@10"] == 1.0
    assert [row[f"full_recall@{k}"] for k in KS] == sorted(
        row[f"full_recall@{k}"] for k in KS
    ), "a turn found at k is still found at every larger k"


def test_one_result_naming_every_cited_turn_is_full_recall():
    """A backend whose single result was derived from all three turns did
    surface all three, and `source_turns` already credits it with them."""
    returned = [{"fact": "x", "provenance": {"projects": ["D1:3", "D2:2", "D2:9"]}}]

    assert score_question(THREE, returned, SESSIONS)["full_recall@1"] == 1.0


@pytest.mark.parametrize("returned", [
    [_fact("D1:3")],
    [_fact("D1:1"), _fact("D1:3")],
    [_fact("D1:1")],
    [],
])
def test_for_a_single_cited_turn_full_recall_is_hit(returned):
    """Nothing to hide where there is one turn to find, so the two agree at
    every k. This is why the single hop rows move so little."""
    single = Question("q-one", "?", "single hop", frozenset({"D1:3"}),
                      frozenset({"D1"}), "a three legged tortoise")

    row = score_question(single, returned, SESSIONS)

    for k in KS:
        assert row[f"full_recall@{k}"] == row[f"hit@{k}"] == row[f"recall@{k}"], k


def test_full_recall_never_exceeds_recall_and_hit():
    """The ordering that makes it readable beside the other two: a question
    with every turn found has recall 1.0 and is a hit."""
    for returned in ([_fact("D1:3")], [_fact("D1:3"), _fact("D2:2")], [_fact("D1:1")]):
        row = score_question(QUESTION, returned, SESSIONS)
        for k in KS:
            assert row[f"full_recall@{k}"] <= row[f"recall@{k}"] <= row[f"hit@{k}"]


def test_full_recall_is_null_wherever_recall_is_null():
    """Unattributed backend, and a question citing no turn. An empty gold set
    is the dangerous one: nothing found equals nothing wanted, so a set
    comparison scores an abstention question as fully recalled unless the
    null comes first."""
    unattributed = score_question(
        THREE, [{"fact": "Lisbon, then Turin"}], SESSIONS, attributed=False
    )
    no_gold = score_question(
        Question("q-none", "?", "abstention", frozenset(), frozenset(), "not said"),
        [_fact("D1:3")], SESSIONS,
    )

    for row in (unattributed, no_gold):
        for k in KS:
            assert row[f"recall@{k}"] is None
            assert row[f"full_recall@{k}"] is None, k


def test_means_averages_full_recall_over_questions():
    """One question fully recalled, one two thirds of the way there: recall
    says 0.833 and half of the questions could be answered."""
    rows = [
        score_question(THREE, [_fact("D2:9"), _fact("D1:3"), _fact("D2:2")], SESSIONS),
        score_question(THREE, [_fact("D1:3"), _fact("D2:2")], SESSIONS),
    ]

    stats = means(rows)

    assert stats["recall@5"] == pytest.approx(5 / 6)
    assert stats["full_recall@5"] == 0.5
    assert {f"full_recall@{k}" for k in KS} <= stats.keys()


def test_means_reads_a_results_file_written_before_the_metric_existed():
    """Rows in a saved .jsonl from an earlier run have no full_recall key.
    They average to None, which renders as a dash, rather than raising or
    reading as zero."""
    row = score_question(THREE, [_fact("D1:3")], SESSIONS)
    old = {k: v for k, v in row.items() if not k.startswith("full_recall@")}

    stats = means([old])

    assert stats["full_recall@10"] is None
    assert stats["recall@10"] == pytest.approx(1 / 3)
    out = Run(dataset="locomo", path="x.json", top_k=30, rows=[old], instances=1)
    assert "FR@10" in render(out)


class _Replay:
    """Returns the first turn of the scope for every question."""

    name = "replay"
    attributes_results = True

    def check(self):
        pass

    def already_ingested(self, group_id, expected):
        return False

    def ingest(self, instance, progress=None):
        self.first = instance.turns[0].key
        return len(instance.turns)

    def settle(self, group_id, expected, progress):
        pass

    def query(self, group_id, question, top_k):
        return [_fact(self.first)]


def test_the_results_file_and_the_json_report_carry_full_recall(tmp_path):
    """Both outputs, through the path a real run takes. The .jsonl is what the
    judged pass and any later recomputation read, so a metric that exists only
    in the summary cannot be rechecked."""
    results = tmp_path / "rows.jsonl"

    out = run_backend(_Replay(), "locomo", LOCOMO, results_path=str(results))

    saved = [json.loads(line) for line in results.read_text().splitlines()]
    assert saved and len(saved) == len(out.rows)
    for row in saved + out.rows:
        for k in KS:
            assert row[f"full_recall@{k}"] in (0.0, 1.0)

    payload = json.loads(json.dumps(report(out)))
    assert payload["overall"]["full_recall@10"] == pytest.approx(
        sum(r["full_recall@10"] for r in saved) / len(saved)
    )
    for stats in payload["by_category"].values():
        assert "full_recall@10" in stats and "full_recall@30" in stats


def test_the_rendered_table_has_one_full_recall_column_and_stays_aligned():
    """FR@10 between recall@30 and hit@10, and every row as wide as the
    header: a column added to the header and not to the rows shifts every
    number after it one place to the left and still prints."""
    rows = [
        score_question(THREE, [_fact("D2:9"), _fact("D1:3"), _fact("D2:2")], SESSIONS),
        score_question(THREE, [_fact("D1:3"), _fact("D2:2")], SESSIONS),
    ]
    out = Run(dataset="locomo", path="x.json", top_k=30, rows=rows, instances=1)

    lines = render(out).splitlines()
    head = next(line for line in lines if line.lstrip().startswith("category"))
    overall = next(line for line in lines if line.lstrip().startswith("overall"))

    assert head.split() == [
        "category", "n", "recall@1", "recall@10", "recall@30", "FR@10",
        "hit@10", "session@10", "MRR",
    ]
    assert len(overall) == len(head)
    # n, then the columns in header order: recall@30 0.833, FR@10 0.500.
    assert overall.split()[4:6] == ["0.833", "0.500"]
    assert "full_recall@k" in render(out), "the table's FR@k is never spelled out"


# --- a backend that cannot say which turn a result came from --------------


def test_an_unattributed_backend_scores_null_not_zero():
    """The number that would make this comparison dishonest.

    Mem0 and Zep call a model on write and store something DERIVED from the
    turns, so "which turn did this come from" can have no single answer. The
    tempting thing is to score a missing attribution as a miss, which reports
    0.0 for a competitor that retrieved exactly the right content and merely
    could not name its source turn. That understates it, in our favour, in the
    one direction a reader of our own benchmark has most reason to suspect.
    """
    returned = [{"fact": "Ada adopted a three legged tortoise"}]

    row = score_question(QUESTION, returned, SESSIONS, attributed=False)

    for metric in ("rr", "recall@5", "full_recall@5", "hit@5", "session@5"):
        assert row[metric] is None, metric
    assert row["attributed"] is False
    # The content WAS retrieved, and the text based metric says so. This is the
    # whole point: null means not computable, not zero.
    assert row["answer_words@5"] == 1.0


def test_the_same_results_with_attribution_do_score():
    """The control. Identical text, with the turn key present, scores."""
    returned = [_fact("D1:3", "Ada adopted a three legged tortoise")]

    row = score_question(QUESTION, returned, SESSIONS)

    assert row["rr"] == 1.0
    assert row["hit@5"] == 1.0
    assert row["attributed"] is True


def test_means_drops_nulls_rather_than_averaging_them_as_zero():
    rows = [
        score_question(QUESTION, [{"fact": "a three legged tortoise"}],
                       SESSIONS, attributed=False),
        score_question(QUESTION, [{"fact": "a three legged tortoise"}],
                       SESSIONS, attributed=False),
    ]

    out = means(rows)

    assert out["MRR"] is None
    assert out["recall@5"] is None
    assert out["full_recall@5"] is None
    assert out["attributed"] is False
    assert "not computable" in out["attribution_unavailable"]
    # Still reports what it honestly can.
    assert out["answer_words@5"] == 1.0
    assert out["n"] == 2


def test_means_says_so_when_every_row_is_attributed():
    rows = [score_question(QUESTION, [_fact("D1:3")], SESSIONS)]

    out = means(rows)

    assert out["attributed"] is True
    assert "attribution_unavailable" not in out
    assert out["MRR"] == 1.0


def test_means_over_a_mix_averages_only_the_rows_that_carry_the_metric():
    """A mixed set should not silently dilute. It cannot arise from one run,
    since a backend is attributed or it is not, but a combined report over
    several backends can hold both and must not average a None in as zero."""
    rows = [
        score_question(QUESTION, [_fact("D1:3")], SESSIONS),
        score_question(QUESTION, [{"fact": "unrelated"}], SESSIONS, attributed=False),
    ]

    out = means(rows)

    assert out["MRR"] == 1.0, "the one attributed row, not 0.5"
    assert out["attributed"] is False, "and it still flags that not every row carried it"


# --- one result, several source turns ------------------------------------


def _multi(keys: list[str], text: str = "something was said") -> dict:
    """A result a model derived from several turns, as Zep returns them."""
    return {"fact": text, "provenance": {"projects": keys}}


def test_a_fact_derived_from_several_turns_is_credited_to_all_of_them():
    """The shape that was wrong, and wrong in our favour.

    Zep derives a fact from several episodes and returns `episode_uuids`
    naming all of them. Scoring one key per result would credit it to one turn
    and score the rest as misses, on a system that genuinely surfaced them.
    Both of QUESTION's gold turns are in this single result.
    """
    row = score_question(QUESTION, [_multi(["D1:3", "D2:2"])], SESSIONS)

    assert row["rr"] == 1.0
    assert row["recall@1"] == 1.0, "both gold turns, from one returned fact"
    assert row["hit@1"] == 1.0
    assert row["session@1"] == 1.0, "and both gold sessions"


def test_the_old_single_key_shape_would_have_scored_that_half():
    """The control that pins down the size of the bias being removed.

    Same content, carrying only one of its two source turns, which is all the
    previous shape could express. Recall halves.
    """
    row = score_question(QUESTION, [_fact("D1:3")], SESSIONS)

    assert row["recall@1"] == 0.5
    assert row["rr"] == 1.0


def test_a_result_with_no_source_at_all_is_not_attributed():
    row = score_question(QUESTION, [{"fact": "no provenance anywhere"}], SESSIONS)

    assert row["attribution_rate"] == 0.0
    assert row["recall@1"] == 0.0


def test_attribution_rate_counts_results_not_keys():
    """Two results, one attributed. The rate is per result, so a fact naming
    five turns does not count five times and flatter the rate."""
    row = score_question(
        QUESTION, [_multi(["D1:3", "D2:2", "D1:1"]), {"fact": "orphan"}], SESSIONS
    )

    assert row["attribution_rate"] == 0.5


def test_source_turns_reads_both_shapes_and_drops_empties():
    assert source_turns({"provenance": {"project": "D1:1"}}) == frozenset({"D1:1"})
    assert source_turns({"provenance": {"projects": ["D1:1", "D2:2"]}}) == frozenset(
        {"D1:1", "D2:2"}
    )
    # A backend that returns a list with blanks in it must not create a key
    # that matches a gold turn by being empty on both sides.
    assert source_turns({"provenance": {"projects": ["", None]}}) == frozenset()
    assert source_turns({"provenance": {"project": ""}}) == frozenset()
    assert source_turns({}) == frozenset()


def test_projects_wins_over_project_when_a_backend_sends_both():
    """`projects` is the richer answer, so it is the one used."""
    result = {"fact": "x", "provenance": {"project": "D1:1", "projects": ["D1:3", "D2:2"]}}

    assert source_turns(result) == frozenset({"D1:3", "D2:2"})


def test_render_survives_a_backend_with_no_attribution():
    """It did not. `line()` formatted every cell with `:.3f`, and a None in a
    float spec raises TypeError, so the first unattributed backend would have
    crashed the summary instead of printing it. A dash is also the honest
    glyph, which 0.000 would not have been."""
    rows = [score_question(QUESTION, [{"fact": "a tortoise"}], SESSIONS, attributed=False)]
    out = Run(dataset="locomo", path="x.json", top_k=30,
              backend="some-backend", attributed=False, rows=rows, instances=1)

    text = render(out)

    assert "some-backend on locomo" in text, "a result has to say what produced it"
    assert "not computable" in text
    assert "0.000" not in text.split("recall@k is the share")[0]


def test_render_still_prints_numbers_for_an_attributed_backend():
    rows = [score_question(QUESTION, [_fact("D1:3")], SESSIONS)]
    out = Run(dataset="locomo", path="x.json", top_k=30,
              backend="echo-mem", attributed=True, rows=rows, instances=1)

    text = render(out)

    assert "echo-mem on locomo" in text
    assert "1.000" in text
    assert "not computable" not in text


# --- resume, which did not work for the case it exists for ----------------


def test_a_partly_written_scope_is_cleared_before_it_is_rewritten():
    """`already_ingested` says a scope interrupted midway is "rewritten rather
    than trusted". Nothing made that true.

    ingest wrote every turn into a scope that still held some of them, and the
    first turn already present came back `not_stored: unchanged`, which the
    echo backend raises `WriteRefused` on. So resume worked for a scope that
    had FINISHED and failed for the one case it exists to handle: a run killed
    partway, which is what happened to the first full LongMemEval attempt and
    what the docstring cites as the reason for the feature.

    Found while adding BEAM, by running the same fixture twice.
    """
    import inspect

    from echo_memory.eval import external
    from echo_memory.eval.backends.echo import EchoBackend

    assert hasattr(EchoBackend, "clear"), (
        "the echo backend cannot empty a scratch scope, so an interrupted run "
        "cannot be resumed"
    )
    source = inspect.getsource(external.run_backend)
    assert 'getattr(backend, "clear"' in source, (
        "run_backend does not clear a partly written scope before rewriting it"
    )
    # Capability-checked rather than required, because a competitor backend
    # cannot necessarily drop a scope it does not own.
    assert "if clear is not None" in source


# --- a scope is only unique within a file --------------------------------


def test_no_two_dataset_files_can_share_a_scope():
    """The bug this exists for, found on an EC2 box on 2026-11-08.

    Every one of these corpora numbers its instances **within a file**, and
    every one ships more than one file: BEAM restarts `conversation_id` at 1
    in each of its four splits, LongMemEval publishes `_s`, `_m` and
    `_oracle` carrying the same `question_id` over very different haystacks,
    and LoCoMo's `sample_id` means nothing outside `locomo10.json`.

    So a run over one file overwrote the scopes of a run over another, and two
    runs at once fought over the same `group_id`. **Nothing raises.** A
    haystack half overwritten by another file scores as a retrieval failure
    and reads as a result - a benchmark bug that produces a number instead of
    an error.
    """
    from echo_memory.eval.external import load_beam

    scopes = {
        instance.group_id
        for path in (FIXTURES / "beam_fixture.json", FIXTURES / "beam_10m_fixture.json")
        for instance in load_beam(str(path))
    }
    tokens = {s.split(":")[1].rsplit("-", 1)[0] for s in scopes}

    assert len(tokens) == 2, f"two different files produced the same scope token: {tokens}"


def test_every_loader_keys_its_scopes_on_the_file():
    """All three, not just the one the bug was found in. A fix applied to the
    loader that happened to expose a class of bug leaves the other two
    carrying it."""
    import inspect

    from echo_memory.eval import external

    for name in ("load_locomo", "load_longmemeval", "load_beam"):
        source = inspect.getsource(getattr(external, name))
        assert "scope_token(path)" in source, f"{name} does not scope on the file"
        assert "{token}-" in source, f"{name} computes a token and does not use it"


def test_the_token_follows_the_contents_not_the_name(tmp_path):
    """A file renamed is the same corpus and must resume; a file edited is a
    different corpus and must not. That is exactly the distinction a digest
    draws and a filename does not."""
    from echo_memory.eval.external import scope_token

    original = FIXTURES / "beam_fixture.json"
    renamed = tmp_path / "something-else.json"
    renamed.write_bytes(original.read_bytes())
    edited = tmp_path / "edited.json"
    edited.write_text(original.read_text().replace("conversation_id", "conversation_id ", 1))

    assert scope_token(str(renamed)) == scope_token(str(original))
    assert scope_token(str(edited)) != scope_token(str(original))
