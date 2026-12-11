"""A second time axis is only as good as the readers that carry it.

`as_of` asks what was true. `known_at` asks what this store had been told.
Adding the second one is cheap in the migration and expensive everywhere
else: every reader that already bounds valid time has to bound transaction
time too, or quietly answer a bitemporal question with half of it.

This is not hypothetical. `authored.candidates` was missed on the first pass
of 0049's read path, and the failure was a `TypeError` only because the
caller had already been updated. Had the caller passed positionally, the
expansion channel would have walked the live graph while the content
channels answered as of an earlier belief, and the answer would have mixed
two states of knowledge with nothing in it saying so.

So it reads as a total mapping rather than a list of fixes. Every function
in `src/echo_memory` that takes `as_of` must also take `known_at`, or appear
in `VALID_TIME_ONLY` with the reason it does not - and an entry whose
function is gone fails too, so the file cannot rot into a record of
decisions nobody can check.
"""

from __future__ import annotations

import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parents[2] / "src" / "echo_memory"

#: Readers that bound valid time and deliberately not transaction time. The
#: key is `path:function`; the value says why one axis is the right number.
VALID_TIME_ONLY = {
    "erasure.py:excluded_after":
        "a retention exemption is a property of when a fact was true, not of "
        "when this store was told about it",
    "index/reader.py:scoped_search":
        "a segment holds valid time only, so query_memory declines the index "
        "when known_at is given; test_a_known_at_read_does_not_go_through_"
        "the_index is what proves it still does",
    "index/graph_reader.py:causal_step":
        "the CSR holds valid time only, and trace_cause has no known_at to "
        "pass it",
    "index/graph_reader.py:contradictions":
        "the CSR holds valid time only, and trace_cause has no known_at to "
        "pass it",
    "consolidation/invariants.py:_live_at":
        "it reads a source dict's valid_from and valid_until, not a row: "
        "there is no transaction time in what it is given",
    "consolidation/invariants.py:check":
        "whether a summary may stand in for its sources is a question about "
        "what was TRUE, and the contributed fixtures specify it in valid "
        "time; it takes no connection and has no second axis to read",
    "retrieval/scratchpad.py:scratchpad":
        "its own public signature offers one axis; giving it two is a "
        "decision about the scratchpad's surface, not a consequence of 0049",
}


def _readers() -> dict[str, list[str]]:
    """Every function taking `as_of`, by `path:function`, with its arg names."""
    out: dict[str, list[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        rel = str(path.relative_to(SRC))
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            a = node.args
            names = [x.arg for x in (a.posonlyargs + a.args + a.kwonlyargs)]
            if "as_of" in names:
                out[f"{rel}:{node.name}"] = names
    return out


def test_the_scan_finds_the_readers_it_is_meant_to_check():
    """A walk that matched nothing would make the assertion below pass."""
    found = _readers()
    assert len(found) > 10, f"only {len(found)} readers take as_of"
    assert "retrieval/query_memory.py:query_memory" in found


def test_every_reader_of_valid_time_also_reads_transaction_time():
    missing = sorted(
        key
        for key, names in _readers().items()
        if "known_at" not in names and key not in VALID_TIME_ONLY
    )
    assert not missing, (
        "these readers bound valid time and not transaction time, so a "
        f"known_at question reaches them as today's belief: {missing}. Thread "
        "known_at, or add an entry to VALID_TIME_ONLY saying why one axis is "
        "right here."
    )


def test_no_exemption_outlives_its_reader():
    """The other half. An exemption for a function that is gone is a claim
    nobody can check, and it silently excuses the next function to take the
    same name."""
    present = set(_readers())
    stale = sorted(k for k in VALID_TIME_ONLY if k not in present)
    assert not stale, f"VALID_TIME_ONLY names readers that are gone: {stale}"
