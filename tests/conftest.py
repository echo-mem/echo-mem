"""Keep the suite out of the machine it runs on.

Echo Index writes segments under `ECHO_MEMORY_INDEX_ROOT`, defaulting to the
user's state directory. It is on by default, and a scope under
`AUTO_BUILD_MAX` gets its first segment from the write path - which is the
right behaviour for an install and the wrong one for a test suite, because
every integration test that writes a fact then projects it into whatever root
is configured.

It was `~/.local/state/echo-memory/index`. One run left 43 scope directories
there, holding real vectors from fixture data, on the developer's own machine.
Nothing failed; it is the kind of mess a suite leaves quietly and somebody
finds months later.

So the root is redirected, and redirected PER TEST.

Session scope was the first attempt and it was wrong in a way worth keeping a
note about. `migrated_db` drops and rebuilds the database between tests; a
session-scoped index root does not move. So a segment built by one test
survived into the next one, which had a fresh database and the same scope
names, and six tests failed in the full suite while passing alone - as-of
reads, cross-scope authorisation and channel attribution among them.

That is the staleness failure this index is designed around, reproduced by
the fixture rather than the code: a segment describing facts the database no
longer has. Per-test scope means a test's index lifetime matches its
database's.

The guard below is the half that keeps this honest. Redirecting the root fixes
today; asserting afterwards that nothing was written outside it is what
notices when somebody adds a path this file does not know about.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

#: Anything the suite must never write to, whatever the environment says.
_FORBIDDEN = (
    Path.home() / ".local" / "state" / "echo-memory",
    Path.home() / ".echo-memory",
)


@pytest.fixture(autouse=True)
def _index_root_is_disposable(tmp_path_factory):
    """Point Echo Index at a temporary root, fresh for every test."""
    root = tmp_path_factory.mktemp("echo-index-root")
    previous = os.environ.get("ECHO_MEMORY_INDEX_ROOT")
    os.environ["ECHO_MEMORY_INDEX_ROOT"] = str(root)

    before = {p: p.exists() for p in _FORBIDDEN}
    yield root

    if previous is None:
        os.environ.pop("ECHO_MEMORY_INDEX_ROOT", None)
    else:
        os.environ["ECHO_MEMORY_INDEX_ROOT"] = previous

    created = [
        str(p) for p, existed in before.items() if not existed and p.exists()
    ]
    assert not created, (
        "the suite wrote to a real location outside its temporary root:\n  "
        + "\n  ".join(created)
        + "\n\nSomething resolved an index root this conftest does not "
        "redirect. Find it and redirect it; do not add the path to the "
        "allowed list, because the next one will be somewhere else again."
    )
