"""The fixture retries alembic once, and only for one reason.

A retry in a test harness is a liability: it turns a reproducible failure
into an intermittent one and moves the cost from the person who broke it to
the person who finds it three weeks later. This one is narrow on purpose,
and these tests are what keeps it narrow.

The reason it exists at all is Apache AGE. It caches label relation OIDs per
backend and the cache goes bad under repeated create/drop cycles, so a full
run - which migrates up and down once per test - meets
`label (relation) cache corrupted` inside migration 0046's
`DROP EXTENSION IF EXISTS age CASCADE`. Six fixture errors in one 1,950-test
run, every one of which passed when its test was run alone.
"""

from __future__ import annotations

import subprocess

import conftest
import pytest


class _Result:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.args = ["alembic"]


def _runs(results, calls):
    def _run(*args, **kwargs):
        calls.append(args)
        return results.pop(0)
    return _run


def test_the_age_cache_bug_is_retried_once(monkeypatch):
    """A new subprocess is a new backend with an empty label cache, which is
    what makes this retry meaningful rather than hopeful."""
    calls = []
    monkeypatch.setattr(
        subprocess, "run",
        _runs([_Result(1, stderr=conftest._AGE_LABEL_CACHE_BUG), _Result(0)], calls),
    )
    conftest._alembic("upgrade", "head")
    assert len(calls) == 2


def test_any_other_failure_is_not_retried(monkeypatch):
    """The whole point. A migration that is actually broken must fail on the
    first attempt and say so, not take twice as long to fail."""
    calls = []
    monkeypatch.setattr(
        subprocess, "run",
        _runs([_Result(1, stderr="relation \"graph_edge\" already exists")], calls),
    )
    with pytest.raises(subprocess.CalledProcessError) as caught:
        conftest._alembic("upgrade", "head")
    assert len(calls) == 1, "a failure that is not AGE's cache bug was retried"
    assert "already exists" in caught.value.stderr, (
        "the reason has to survive into the exception, or capture_output "
        "turns a readable failure into a bare exit code"
    )


def test_the_cache_bug_twice_still_fails(monkeypatch):
    """Retrying once is a workaround for a flake. Retrying until it passes
    would be a way of never finding out that it stopped being one."""
    calls = []
    monkeypatch.setattr(
        subprocess, "run",
        _runs(
            [_Result(1, stderr=conftest._AGE_LABEL_CACHE_BUG)] * 2,
            calls,
        ),
    )
    with pytest.raises(subprocess.CalledProcessError):
        conftest._alembic("upgrade", "head")
    assert len(calls) == 2
