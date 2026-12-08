"""No `::graphid` may be cast against a column migration 0043 made bigint.

0043 retyped the eight columns that point at a fact. Every cast to `graphid`
against one of them is now wrong, and the failure is a runtime
`operator does not exist: graphid = bigint` from whichever query happens to
run - which is loud, but only once something reaches that line.

Finding them by running the suite took several passes: a subset went green,
the full run found five more in files the subset never touched, and two of
those were in test fixtures rather than in `src`. A text search finds all of
them at once and keeps finding them, which is the difference between fixing
this and having fixed it.

There used to be an exemption here. `graphid` casts that targeted AGE's OWN
columns were correct, so a statement that also named a label table was left
alone - `erasure.py` read and deleted from both halves in one place and was
the reason the carve-out existed. Nothing in `src` or `tests` reads a label
table any more, so the exemption protects no real statement and only hides
the cast it was meant to excuse. It is gone, and a graphid cast in a
statement naming a retyped table is an offender wherever it appears.

The shape of the check is unchanged: it looks for the combination - a graphid
cast in a statement that names a retyped table - rather than for the cast
alone, because that combination is what produces the runtime error.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: Columns migration 0043 retyped to bigint, by the table that holds them.
RETYPED = {
    "fact_embedding": "edge_id",
    "node_embedding": "node_id",
    "fact_attestation": "edge_id",
    "fact_evidence": "edge_id",
    "fact_verification": "edge_id",
    "causal_hint_scan": "edge_id",
    "audit_entry": "affected_edge_ids",
}

GRAPHID = re.compile(r"::\s*(?:ag_catalog\.)?graphid\b|::\s*text\[\]\s*::\s*(?:ag_catalog\.)?graphid\[\]")

# A statement is any run of lines inside one triple-quoted or adjacent-string
# SQL blob. Splitting on blank lines is close enough and errs toward flagging.
SPLIT = re.compile(r"\n\s*\n")


def _files():
    for base in ("src", "tests"):
        for p in (ROOT / base).rglob("*.py"):
            if "migrations" in p.parts or p.name == Path(__file__).name:
                continue
            yield p


@pytest.mark.parametrize("table,column", sorted(RETYPED.items()))
def test_no_graphid_cast_in_a_statement_naming(table: str, column: str) -> None:
    offenders: list[str] = []
    for path in _files():
        text = path.read_text()
        if table not in text:
            continue
        for chunk in SPLIT.split(text):
            if table in chunk and GRAPHID.search(chunk):
                line = next(
                    (
                        n
                        for n, ln in enumerate(chunk.splitlines(), 1)
                        if GRAPHID.search(ln)
                    ),
                    0,
                )
                snippet = chunk.splitlines()[line - 1].strip() if line else chunk[:80]
                offenders.append(f"{path.relative_to(ROOT)}: {snippet}")

    assert not offenders, (
        f"public.{table}.{column} is bigint since migration 0043, but these cast to graphid "
        f"against it:\n  " + "\n  ".join(offenders)
    )
