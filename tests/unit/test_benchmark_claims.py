"""The README's benchmark figures have to be the ones that were measured.

The README is the page somebody reads before deciding whether to try this, and
every number on it is a claim about a run that happened. Those claims have gone
stale twice. The hosted price sat at $99 for weeks after it moved to $149,
which is now guarded; and the LoCoMo row sat at the 2026-09-26 figures for
eight weeks after a better run on 2026-10-27, so the front page **understated**
this project's own retrieval by four points of recall.

Understating is the more interesting direction, because nobody reports it. A
number that flatters gets caught by whoever it embarrasses; a number that
undersells is simply believed.

So this asserts **agreement** rather than presence, per the lesson in
test_licence_claims.py: a guard that checks the right figure appears somewhere
cannot see the stale one sixty lines away. There is exactly one source for
these numbers, the anchored table in docs/BENCHMARKS.md, and both the README
and this test read it.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
BENCHMARKS = ROOT / "docs/BENCHMARKS.md"

#: Marks which recorded run the README quotes. In the document rather than in a
#: fixture beside it, because a fixture is a second copy of the numbers and the
#: whole failure being guarded here is two copies disagreeing. Updating the
#: README's figures means moving this comment to a newer run's table.
ANCHOR = "<!-- locomo-baseline"

#: Column name to its position in the BENCHMARKS table, after the leading
#: category and n. Named rather than indexed blindly: a column inserted into
#: that table would otherwise shift every number silently.
COLUMNS = ("recall@1", "recall@10", "recall@30", "hit@10", "session@10", "MRR")


def measured() -> dict[str, float]:
    """The overall row of the anchored LoCoMo run, as numbers."""
    text = BENCHMARKS.read_text()
    assert ANCHOR in text, (
        f"{ANCHOR} is gone from docs/BENCHMARKS.md, so nothing says which run "
        f"the README quotes. Put it back above the table the README's figures "
        f"come from."
    )
    after = text.split(ANCHOR, 1)[1]
    row = re.search(r"^\|\s*\*\*overall\*\*\s*\|(.+)$", after, re.MULTILINE)
    assert row, "no **overall** row follows the anchor"

    cells = [c.strip().strip("*") for c in row.group(1).split("|") if c.strip()]
    # The first cell is n, formatted with a thousands separator.
    values = cells[1:]
    assert len(values) == len(COLUMNS), (
        f"the anchored table has {len(values)} measure columns, this test "
        f"expects {len(COLUMNS)}: {COLUMNS}. A column was added or removed, "
        f"which moves every number."
    )
    return dict(zip(COLUMNS, (float(v) for v in values), strict=True))


def claimed() -> dict[str, float]:
    """The four figures the README publishes for LoCoMo."""
    row = re.search(r"^\|\s*LoCoMo retrieval[^|]*\|(.+?)\|", README.read_text(),
                    re.MULTILINE)
    assert row, "the README no longer has a LoCoMo retrieval row"

    out = {}
    for name in ("recall@10", "hit@10", "MRR", "session@10"):
        found = re.search(rf"{re.escape(name)}\s+\*{{0,2}}([0-9.]+)", row.group(1))
        assert found, f"the README's LoCoMo row does not state {name}"
        out[name] = float(found.group(1))
    return out


def test_the_readme_quotes_the_run_it_points_at():
    """The bug this file exists for. On 2026-11-07 the README said recall@10
    0.601, hit@10 0.658, MRR 0.460, session@10 0.850 - the 2026-09-26 run -
    while BENCHMARKS.md recorded 0.643, 0.700, 0.485, 0.907 from 2026-10-27
    over the identical corpus and the identical 1,982 questions.

    Both the slide deck and the project page carried the older set, so the
    stale number had already propagated into work being shown to other people
    before anybody noticed.
    """
    run, readme = measured(), claimed()

    for name, value in readme.items():
        assert value == run[name], (
            f"the README says {name} {value} and the anchored run measured "
            f"{run[name]}. One of them is wrong, and editing the README "
            f"without moving the anchor is not how this is fixed."
        )


def test_the_readme_names_the_question_and_turn_counts_of_that_run():
    """The denominators, which are what make the figures mean anything. 1,982
    questions over 5,882 turns is the whole of LoCoMo; a subset would score
    differently and read identically."""
    row = re.search(r"^\|\s*LoCoMo retrieval([^|]*)\|", README.read_text(), re.MULTILINE)
    assert row, "the README no longer has a LoCoMo retrieval row"

    assert "1,982 questions" in row.group(1)
    assert "5,882 turns" in row.group(1)

    after = BENCHMARKS.read_text().split(ANCHOR, 1)[1]
    overall = re.search(r"^\|\s*\*\*overall\*\*\s*\|\s*\*\*([\d,]+)\*\*", after, re.MULTILINE)
    assert overall and overall.group(1) == "1,982", (
        "the anchored run does not score 1,982 questions, so the README's "
        "denominator belongs to a different run than its numbers"
    )


def test_the_longmemeval_row_agrees_with_its_own_table():
    """The other external row. Not anchored, because LongMemEval has had one
    run: this asserts the README's three figures appear in the overall row of
    that run's table, which is the same agreement check with a cheaper way of
    finding the table."""
    readme = re.search(r"^\|\s*LongMemEval retrieval([^|]*)\|(.+?)\|",
                       README.read_text(), re.MULTILINE)
    assert readme, "the README no longer has a LongMemEval retrieval row"

    stated = {
        name: float(re.search(rf"{re.escape(name)}\s+\*{{0,2}}([0-9.]+)",
                              readme.group(2)).group(1))
        for name in ("session@10", "recall@10", "MRR")
    }

    rows = re.findall(r"^\|\s*\*\*overall\*\*\s*\|\s*\*\*90\*\*\s*\|(.+)$",
                      BENCHMARKS.read_text(), re.MULTILINE)
    assert rows, "no 90 question overall row in BENCHMARKS.md"
    cells = [float(c.strip().strip("*")) for c in rows[-1].split("|") if c.strip()]
    run = dict(zip(COLUMNS, cells, strict=True))

    for name, value in stated.items():
        assert value == run[name], (
            f"the README says LongMemEval {name} {value}, the table says {run[name]}"
        )


# --- the full recall table --------------------------------------------------

#: Marks the table that records full recall. Its own anchor rather than a
#: seventh column on the baseline's, because it is a different run and the
#: README does not quote it: widening the anchored table would have meant
#: re-recording six published figures to add one.
FULL_RECALL_ANCHOR = "<!-- locomo-full-recall"

FULL_RECALL_COLUMNS = ("cited turns", "recall@10", "FR@10", "recall@30", "FR@30")


def _table(after: str) -> tuple[list[str], dict[str, list[str]]]:
    """The first markdown table in `after`: its header cells, and each row's
    cells keyed by its category with the bold stripped."""
    lines: list[str] = []
    for line in after.splitlines():
        if line.startswith("|"):
            lines.append(line)
        elif lines:
            break
    assert len(lines) > 2, "no table follows the anchor"

    def cells(line: str) -> list[str]:
        return [c.strip().strip("*") for c in line.strip().strip("|").split("|")]

    return cells(lines[0]), {row[0]: row[1:] for row in map(cells, lines[2:])}


def full_recall() -> dict[str, dict[str, float]]:
    """Every row of the full recall table, by category, as numbers."""
    text = BENCHMARKS.read_text()
    assert FULL_RECALL_ANCHOR in text, (
        f"{FULL_RECALL_ANCHOR} is gone from docs/BENCHMARKS.md, so the full "
        f"recall figures are no longer checked by anything."
    )
    head, rows = _table(text.split(FULL_RECALL_ANCHOR, 1)[1])
    # By name, for the reason COLUMNS gives: a column inserted or reordered
    # would otherwise move every number and still parse.
    assert tuple(head[2:]) == FULL_RECALL_COLUMNS, (
        f"the full recall table's columns are {head[2:]}, this test reads "
        f"{FULL_RECALL_COLUMNS}"
    )
    return {
        category: {
            "n": float(cells[0].replace(",", "")),
            **dict(zip(FULL_RECALL_COLUMNS, map(float, cells[1:]), strict=True)),
        }
        for category, cells in rows.items()
    }


def test_full_recall_is_never_above_the_recall_it_qualifies():
    """What the metric means, held against the figures written down for it. A
    question with every cited turn in the top k has recall 1.0 there, so the
    share of such questions cannot exceed mean recall, and a turn found at 10
    is still found at 30. Two columns transposed while editing, which is the
    likeliest way this table goes wrong, fails here."""
    rows = full_recall()
    assert len(rows) == 6, f"expected overall and five categories, read {sorted(rows)}"

    for category, row in rows.items():
        assert row["FR@10"] <= row["recall@10"], category
        assert row["FR@30"] <= row["recall@30"], category
        assert row["FR@10"] <= row["FR@30"], category
        assert row["recall@10"] <= row["recall@30"], category
        assert row["cited turns"] >= 1.0, (
            f"{category}: the loader drops a question citing no turn, so the "
            f"mean cannot be under one"
        )


def test_the_full_recall_overall_row_is_the_mean_of_its_categories():
    """The table agreeing with itself. Every question is in exactly one
    category, so the overall row is the n-weighted mean of the others and a
    mistyped cell in either breaks the equality. Each cell is rounded to its
    printed precision, so the two sides can differ by one unit of it and no
    more."""
    rows = full_recall()
    overall = rows.pop("overall")
    total = sum(row["n"] for row in rows.values())

    assert total == overall["n"], (
        f"the categories hold {total:,.0f} questions and the overall row says "
        f"{overall['n']:,.0f}"
    )
    for name in FULL_RECALL_COLUMNS:
        weighted = sum(row["n"] * row[name] for row in rows.values()) / total
        unit = 0.01 if name == "cited turns" else 0.001
        assert abs(weighted - overall[name]) <= unit, (
            f"overall {name} is written as {overall[name]} and its category "
            f"rows average to {weighted:.4f}"
        )


def test_the_full_recall_table_scores_the_questions_the_baseline_does():
    """The denominators again. This table sits under the anchored baseline and
    is read beside it, so it has to be over the same questions split the same
    way: a row recomputed on a subset would read identically and mean
    something else."""
    text = BENCHMARKS.read_text()
    _, baseline = _table(text.split(ANCHOR, 1)[1].split("-->", 1)[1])
    _, ours = _table(text.split(FULL_RECALL_ANCHOR, 1)[1])

    assert {c: cells[0] for c, cells in ours.items()} == {
        c: cells[0] for c, cells in baseline.items()
    }


#: What the 2026-12-12 run counted, as whole numbers, so every cell of the
#: table is held to the count it was rounded from rather than to its
#: neighbours. Per category: questions, cited turns summed over them, and the
#: questions with every cited turn inside the top 10 and the top 30.
#:
#: To recompute: for each row of the run's `--results` file a question is
#: fully recalled at k when its `recall@k` is 1.0 (from this version on, when
#: its `full_recall@k` is 1.0), and `turns` is the sum of `len(gold_turns)`
#: over the same questions as `load_locomo` reads them from locomo10.json.
#:
#: This is a second copy of the numbers, which the top of this file argues
#: against, and it is here because the first version of this guard proved the
#: argument has a limit: agreement between an overall row and its categories
#: leaves each category cell slack of 0.001 divided by its share of the
#: questions, which for open domain is 0.02. A copy that is integers is at
#: least one that cannot be mistyped into another plausible rounding.
FULL_RECALL_COUNTS = {
    "overall": {"n": 1982, "turns": 2814, "full@10": 1175, "full@30": 1336},
    "temporal": {"n": 321, "turns": 375, "full@10": 213, "full@30": 240},
    "single hop": {"n": 841, "turns": 896, "full@10": 582, "full@30": 649},
    "adversarial": {"n": 446, "turns": 460, "full@10": 319, "full@30": 352},
    "multi hop": {"n": 282, "turns": 883, "full@10": 40, "full@30": 71},
    "open domain": {"n": 92, "turns": 200, "full@10": 21, "full@30": 24},
}

#: Mean recall is a mean of fractions with different denominators, so there is
#: no small integer to hold it to. Pinned as printed, from the same rows:
#: `statistics.mean(row["recall@k"])` per category, to three places.
FULL_RECALL_RUN_RECALL = {
    "overall": (0.642, 0.725),
    "temporal": (0.692, 0.775),
    "single hop": (0.709, 0.784),
    "adversarial": (0.722, 0.794),
    "multi hop": (0.361, 0.503),
    "open domain": (0.319, 0.362),
}


def test_every_cell_of_the_full_recall_table_is_the_count_it_was_rounded_from():
    """The check the weighted mean could not make. Multi hop FR@10 written as
    0.147, 0.137 or 0.150 instead of 0.142 passed every test above it, and so
    did open domain 0.228 as 0.223 or 0.240 and its cited turns 2.17 as 2.07:
    a small category barely moves an overall mean, and the rows this table
    exists for are the small ones."""
    rows = full_recall()
    assert set(rows) == set(FULL_RECALL_COUNTS)

    for category, counted in FULL_RECALL_COUNTS.items():
        row, n = rows[category], counted["n"]
        assert row["n"] == n, category
        assert row["cited turns"] == round(counted["turns"] / n, 2), (
            f"{category}: {counted['turns']} cited turns over {n} questions is "
            f"{counted['turns'] / n:.2f}, the table says {row['cited turns']}"
        )
        for k in (10, 30):
            assert row[f"FR@{k}"] == round(counted[f"full@{k}"] / n, 3), (
                f"{category}: {counted[f'full@{k}']} of {n} questions had "
                f"every cited turn in the top {k}, which is "
                f"{counted[f'full@{k}'] / n:.3f}; the table says {row[f'FR@{k}']}"
            )
        assert (row["recall@10"], row["recall@30"]) == FULL_RECALL_RUN_RECALL[category], (
            f"{category}: recall@10 and recall@30 are not the run's"
        )


def test_the_pinned_counts_agree_with_each_other():
    """The copy held to itself, so a count mistyped here is caught here: the
    five categories partition the questions, so each column of counts sums to
    the overall row exactly, with no rounding to hide in."""
    categories = [c for name, c in FULL_RECALL_COUNTS.items() if name != "overall"]

    for key, total in FULL_RECALL_COUNTS["overall"].items():
        assert sum(c[key] for c in categories) == total, key
    for name, counted in FULL_RECALL_COUNTS.items():
        assert counted["full@10"] <= counted["full@30"] <= counted["n"] <= counted["turns"], name


# --- the same run split by cited turns, and the sentences around both ------

SPLIT_ANCHOR = "<!-- locomo-cited-turn-split"

SPLIT_COLUMNS = ("recall@10", "FR@10", "FR@30")

#: The same rows as FULL_RECALL_COUNTS, grouped by `len(gold_turns)` instead
#: of by category. recall@10 as printed, for the reason given above.
SPLIT_COUNTS = {
    "one turn": {"n": 1559, "full@10": 1110, "full@30": 1220, "recall@10": 0.712},
    "more than one turn": {"n": 423, "full@10": 65, "full@30": 116, "recall@10": 0.382},
}

#: `turns_written` and `seconds` (323.4) from the run's --json. Neither is in a
#: table, so there is nothing in the document to hold the sentence to.
FULL_RECALL_RUN = {"turns": 5882, "seconds": 323}

SECTION = "### Full recall, 2026-12-12"


def test_the_cited_turn_split_is_the_count_behind_each_cell():
    """These figures were first written as a sentence, where nothing could
    read them. As a table they are held the way the one above is, and to it:
    a question cites one turn or more than one, so the two rows sum to the
    overall row's counts exactly."""
    text = BENCHMARKS.read_text()
    assert SPLIT_ANCHOR in text, f"{SPLIT_ANCHOR} is gone from docs/BENCHMARKS.md"
    head, rows = _table(text.split(SPLIT_ANCHOR, 1)[1])
    assert tuple(head[2:]) == SPLIT_COLUMNS
    assert set(rows) == set(SPLIT_COUNTS)

    for name, counted in SPLIT_COUNTS.items():
        n, *cells = rows[name]
        row = dict(zip(SPLIT_COLUMNS, map(float, cells), strict=True))
        assert int(n.replace(",", "")) == counted["n"], name
        assert row["recall@10"] == counted["recall@10"], name
        for k in (10, 30):
            assert row[f"FR@{k}"] == round(counted[f"full@{k}"] / counted["n"], 3), (
                f"{name}: {counted[f'full@{k}']} of {counted['n']} is "
                f"{counted[f'full@{k}'] / counted['n']:.3f}, the table says "
                f"{row[f'FR@{k}']}"
            )

    for key in ("n", "full@10", "full@30"):
        assert sum(c[key] for c in SPLIT_COUNTS.values()) == FULL_RECALL_COUNTS["overall"][key], key
    # One cited turn is found or it is not, so the share of it found and the
    # share of questions with all of it found are one number.
    one = SPLIT_COUNTS["one turn"]
    assert one["recall@10"] == round(one["full@10"] / one["n"], 3)


def _full_recall_prose() -> str:
    """The section's sentences on one line each side of nothing: tables and
    comments removed, whitespace collapsed, so a figure can be matched across
    a line break."""
    text = BENCHMARKS.read_text()
    assert SECTION in text, f"the {SECTION!r} heading is gone from docs/BENCHMARKS.md"
    section = text.split(SECTION, 1)[1].split("\n### ", 1)[0]
    section = re.sub(r"<!--.*?-->", " ", section, flags=re.DOTALL)
    return " ".join(
        " ".join(line for line in section.splitlines() if not line.startswith("|")).split()
    )


def test_the_sentences_around_the_full_recall_table_quote_its_cells():
    """The headline is the sentence people will repeat, and it sat under the
    table it summarises with nothing reading it. Each figure in the prose is
    matched in its own sentence and held to the cell it restates, and then the
    prose is searched for any decimal not accounted for that way, so a figure
    added later cannot arrive unguarded."""
    prose, rows = _full_recall_prose(), full_recall()
    quoted: list[str] = []

    def held(pattern: str, *expected: float) -> None:
        found = re.search(pattern, prose)
        assert found, f"the full recall section no longer says: {pattern}"
        got = tuple(float(g.replace(",", "")) for g in found.groups())
        assert got == expected, (
            f"the sentence matching {pattern!r} says {got} and the table says {expected}"
        )
        quoted.extend(found.groups())

    held(r"Multi hop recall@10 of ([\d.]+\d) was ([\d.]+\d) of questions",
         rows["multi hop"]["recall@10"], rows["multi hop"]["FR@10"])
    held(r"At 30 facts it is ([\d.]+\d),", rows["multi hop"]["FR@30"])
    held(r"counts ([\d.]+\d) cited turns per multi hop question on average "
         r"against ([\d.]+\d) for single hop",
         rows["multi hop"]["cited turns"], rows["single hop"]["cited turns"])
    held(r"overall recall@10 reads ([\d.]+\d) here and ([\d.]+\d) there",
         rows["overall"]["recall@10"], measured()["recall@10"])
    held(r"([\d,]+) turns into an empty scratch database in (\d+) seconds, "
         r"([\d,]+) questions",
         FULL_RECALL_RUN["turns"], FULL_RECALL_RUN["seconds"], rows["overall"]["n"])
    # The worked example in the definition: two cited turns of three.
    held(r"two of a question's three is ([\d.]+\d)\.", round(2 / 3, 3))

    decimals = re.findall(r"\d\.\d{2,}", prose)
    assert sorted(decimals) == sorted(q for q in quoted if re.fullmatch(r"\d\.\d{2,}", q)), (
        f"the full recall prose states {sorted(decimals)}; a decimal in it is "
        f"not matched to a cell by this test"
    )
