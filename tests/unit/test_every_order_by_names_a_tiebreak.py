"""An ORDER BY whose last term is not unique is not an order.

This is the fifth instance of one defect class in this codebase, which is
why it is a guard rather than another fix. The four before it:

1. The traversal channel ordered a seed's neighbours by row order.
2. The audit log returned same-timestamp entries by row order.
3. `_lexical_any_candidates` ended at `ORDER BY score DESC`. `ts_rank` has
   no IDF and no length normalisation, so scores collapse: across 324 real
   prompts the rank-3 and rank-4 scores were exactly equal in 59% of them,
   and the hook injects three. Which fact a user saw was decided by scan
   order.
4. `eval/sweep.read_corpus`, 2026-12-07, moving off AGE. `t_valid` is a
   whole second, so a seeded corpus ties and the prefix a benchmark measures
   changed between runs.

The shape is always the same: a key that LOOKS unique (a score, a rank, a
timestamp) is not, and nothing says so until output moves between runs. It
is worst under LIMIT, where a tie does not reorder the answer, it changes
which rows are in it.

## How this reads

Every `ORDER BY` in `src/echo_memory` must END in a term this file lists as
unique, or appear in `DELIBERATE` with a reason. `DELIBERATE` is a total
mapping, not an allowlist of names: a new unordered `ORDER BY` fails until
somebody writes down why, and an entry whose statement has gone also fails,
so the file cannot rot into a list of things that used to be true.

Only statements are scanned. A bare string expression - a docstring, or a
comment written as one - is skipped, because a module that explains an
ordering is not a module that performs one. That rule found its own first
case: `query_memory` had a DELIBERATE entry for `ORDER BY random()`, a
statement replaced long ago and surviving only in the paragraph that
describes replacing it. Reading prose as SQL had kept the rot test blind to
exactly the rot it exists to find.
"""

from __future__ import annotations

import ast
import pathlib
import re

SRC = pathlib.Path(__file__).resolve().parents[2] / "src" / "echo_memory"

#: Terms that are unique within any one result set here: a primary key, or a
#: per-scope sequence. A trailing DESC/ASC is stripped before the comparison.
UNIQUE = {
    "id", "ae.id", "a.id", "e.id", "m.id", "f.id",
    "edge_id", "e.edge_id", "f.edge_id", "fe.edge_id", "a.edge_id",
    "node_id", "n.node_id", "ne.node_id",
    "seq", "a.seq", "bundle_id", "event_id",
}

#: Statements that end on a non-unique term on purpose. The key is the file
#: and the ORDER BY tail exactly as it appears; the value says why.
DELIBERATE = {
    ("retrieval/query_memory.py", "md5(edge_id::text) LIMIT %s"):
        "a deterministic pseudo-random sample, already keyed on the unique id",
    ("retrieval/query_memory.py", "sim)"):
        "an inner ordering inside a window function, re-ranked by the caller",
    ("retrieval/query_memory.py", "fe.embedding <#> %s::vector"):
        "vector distance over a float; ties are re-scored in numpy by the caller",
    ("retrieval/causality.py", "ne.embedding <#> %s::vector"):
        "vector distance; see query_memory",
    ("ingestion/resolution.py", "ne.embedding <#> %s::vector"):
        "vector distance; see query_memory",
    ("trial/check.py", "b.embedding <#> a.embedding"):
        "vector distance; see query_memory",
    ("ingestion/capture.py", "CASE source"):
        "a priority ordering whose ties the caller folds into one bucket",
    ("eval/independent.py", "configuration"):
        "a grouping key for a report; every row is printed, none is dropped",
    ("eval/independent.py", "1"):
        "a grouping key for a report; every row is printed, none is dropped",
    ("trial/reads.py", "count(*) DESC"):
        "collected into a dict by the caller, so the order is discarded",
    ("trial/reads.py", "2 DESC"):
        "collected into a dict by the caller, so the order is discarded",
    ("erasure.py", "completed_at"):
        "the full erasure log, printed whole; no LIMIT and no selection",
    ("erasure.py", "requested_at DESC"):
        "the full request log, printed whole; no LIMIT and no selection",
    ("retention.py", "created_at DESC"):
        "the full policy history, printed whole; no LIMIT and no selection",
    ("exchange/importer.py", "created_at, group_id"):
        "a scan over every quarantined scope; every row is processed",
    ("exchange/importer.py", "promoted_at"):
        "the full promotion log, printed whole; no LIMIT and no selection",
    ("trial/observations.py", "started_on DESC LIMIT 1"):
        "one trial per deployment by construction; the column is effectively unique",
    ("trial/observations.py", "started_on"):
        "the full trial list, printed whole; no LIMIT and no selection",
    ("intelligence/lessons.py", "node_id"):
        "the unique key itself",
    ("graph/cardinality.py", "relation_type"):
        "the primary key within the one scope the statement is filtered to",
    ("graph/relation_alias.py", "alias LIMIT 1"):
        "the primary key within the one scope the statement is filtered to",
    ("graph/relation_alias.py", "canonical, alias"):
        "ends on the primary key within the one scope the statement is "
        "filtered to",
    ("retrieval/index_recall.py", "md5(embedding::text) LIMIT %s"):
        "a deterministic pseudo-random sample. The key is NOT unique - two "
        "identical facts embed to the same vector and so hash alike - but a "
        "tiebreak would change nothing that is measured: the caller wants "
        "vectors, and duplicate rows under one hash supply the same vector, "
        "so whichever is picked the sample is identical. Keyed on the "
        "embedding rather than on edge_id because edge_id is a sequence, and "
        "ordering by it drew a different sample in every store",
}

_ORDER_BY = re.compile(r"\bORDER BY\b(.*)", re.IGNORECASE)
_TRAILING = re.compile(r"\s*(?:LIMIT\b.*)?$", re.IGNORECASE)


def _prose_lines(source: str) -> set[int]:
    """Every line held by a bare string expression: a docstring or a comment
    written as one.

    A module that EXPLAINS an ordering is not a module that performs one, and
    this file is read by people who write about SQL in prose. The distinction
    is structural rather than a word match: SQL reaches the database as an
    argument to `execute`, never as a statement whose whole value is a string
    nobody binds. An earlier version skipped one sentence by its first word,
    which only ever hid the sentence somebody had already written.
    """
    lines: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and node.end_lineno is not None
        ):
            lines.update(range(node.lineno, node.end_lineno + 1))
    return lines


def _clauses() -> list[tuple[str, int, str]]:
    out = []
    for path in sorted(SRC.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        rel = str(path.relative_to(SRC))
        source = path.read_text()
        prose = _prose_lines(source)
        for n, line in enumerate(source.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") or n in prose:
                continue
            m = _ORDER_BY.search(line)
            if not m:
                continue
            # Strip whatever ends the Python literal the SQL is written in:
            # a quote, a comma, a closing backtick in an f-string.
            tail = m.group(1).strip().rstrip('`"\',').strip()
            if not tail:
                continue
            out.append((rel, n, tail))
    return out


def _last_term(tail: str) -> str:
    body = _TRAILING.sub("", tail).strip()
    term = body.split(",")[-1].strip()
    return re.sub(r"\s+(?:ASC|DESC)$", "", term, flags=re.IGNORECASE).strip()


def test_the_scan_finds_the_statements_it_is_meant_to_check():
    """A regex that matched nothing would make every assertion below pass."""
    found = _clauses()
    assert len(found) > 40, f"only {len(found)} ORDER BY clauses found"
    assert any(f == "eval/sweep.py" for f, _, _ in found), "sweep not scanned"


def test_a_sentence_about_an_ordering_is_not_an_ordering():
    """The prose skip must actually skip, and must not swallow real SQL.

    Without the first half this guard reports a docstring; without the second
    it stops reading the file that explains itself best.
    """
    source = (
        '''"""Every retrieval ends ORDER BY embedding <#> %s, which is prose."""\n'''
        "def go(conn):\n"
        '    return conn.execute("SELECT 1 FROM t ORDER BY score DESC")\n'
    )
    prose = _prose_lines(source)
    assert prose == {1}, prose
    kept = [
        n
        for n, line in enumerate(source.splitlines(), 1)
        if _ORDER_BY.search(line) and n not in prose
    ]
    assert kept == [3], kept


def test_every_order_by_ends_on_a_unique_term_or_says_why_not():
    unexplained = []
    for rel, line, tail in _clauses():
        if _last_term(tail) in UNIQUE:
            continue
        body = _TRAILING.sub("", tail).strip()
        if (rel, tail) in DELIBERATE or (rel, body) in DELIBERATE:
            continue
        unexplained.append(f"{rel}:{line}  ORDER BY {tail}")
    assert not unexplained, (
        "these orderings end on a term that is not unique. Add a tiebreak, or "
        "add an entry to DELIBERATE saying why ties are acceptable here:\n  "
        + "\n  ".join(unexplained)
    )


def test_no_deliberate_entry_describes_a_statement_that_is_gone():
    """The other half, and the reason this is a mapping rather than a list.

    An exception nobody can see any more is not documentation, it is a claim
    about code that no longer exists - and it quietly re-admits the next
    statement that happens to match the same text.
    """
    present = set()
    for rel, _, tail in _clauses():
        present.add((rel, tail))
        present.add((rel, _TRAILING.sub("", tail).strip()))
    stale = sorted(f"{rel}  ORDER BY {tail}" for rel, tail in DELIBERATE if (rel, tail) not in present)
    assert not stale, "DELIBERATE describes statements that are gone:\n  " + "\n  ".join(stale)
