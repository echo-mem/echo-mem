"""`forget --confirm` must report what it erased even when the vacuum fails.

The erasure is committed and irreversible before the vacuum runs, so the step
AFTER the point of no return decided whether the operator was told anything
about what happened before it.
"""

from __future__ import annotations

import types

import pytest

from echo_memory import erasure
from echo_memory.cli import forget


class _Config:
    def group_id(self, scope):
        return "g1"


def _args(**over):
    base = {
        "scope": "solo", "log": False, "search": None, "fact": "123",
        "entity": None, "whole_scope": False, "confirm": True,
        "by": "test", "reason": None, "ref": None,
    }
    base.update(over)
    return types.SimpleNamespace(**base)


@pytest.fixture
def _erasure_that_commits(monkeypatch):
    """`erase` succeeds; the caller decides what `vacuum` does."""
    plan = erasure.Plan("fact", "g1", ["1"], ["2"], subject=None)
    monkeypatch.setattr(erasure, "plan", lambda *a, **k: plan)
    monkeypatch.setattr(erasure, "erase", lambda *a, **k: {
        "edges": 1, "nodes": 2, "audit_rows_redacted": 3, "erasure_id": 7,
    })
    monkeypatch.setattr(forget, "_preview", lambda *a, **k: [])
    return plan


def test_a_failed_vacuum_still_prints_what_was_erased(
    _erasure_that_commits, monkeypatch, capsys
):
    """The erasure is committed and irreversible by the time the vacuum runs.

    An exception escaping used to print a traceback INSTEAD of the summary,
    so the single run where something went wrong was the single run that
    never told the operator what had been destroyed.
    """
    def _boom(conn, group_id):
        raise RuntimeError("could not VACUUM public.graph_edge: permission denied")

    monkeypatch.setattr(erasure, "vacuum", _boom)

    code = forget.run(_args(), _Config(), conn=object())
    out = capsys.readouterr().out

    assert "Erased 1 fact(s) and 2 entit(y/ies)" in out, (
        "the receipt for an irreversible operation was lost to the failure "
        "of the step after it"
    )
    assert "recorded as erasure 7" in out
    assert "permission denied" in out, "the vacuum failure must still be reported"
    assert "recoverable" in out, (
        "a failed vacuum leaves the bytes in the table files, and the "
        "operator has to be told that specifically"
    )
    assert code == 1, "a run that did not finish must not exit 0"


def test_a_successful_vacuum_still_exits_zero(
    _erasure_that_commits, monkeypatch, capsys
):
    """The other half: the fix must not turn every erasure into a failure."""
    monkeypatch.setattr(erasure, "vacuum", lambda conn, group_id: None)
    code = forget.run(_args(), _Config(), conn=object())
    out = capsys.readouterr().out
    assert code == 0
    assert "Erased 1 fact(s)" in out
    assert "recoverable" not in out
