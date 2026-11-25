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

The second thing here is about a failure mode rather than a fixture:
pinning the embedding model to the local cache.

`LocalEmbedder` constructs a `SentenceTransformer`, and sentence-transformers
asks the HuggingFace hub about the model before it will use a copy already on
disk. When the hub is reachable that costs a round trip. When it is reachable
but not answering - a captive portal, a proxy that accepts the connection and
then says nothing, a flaky link - the read blocks, and nothing in the suite
bounds it. Observed 2026-11-25: a run sat at 29% for ten and a half hours with
no output, no CPU and an open TLS socket, and looked from the outside exactly
like a slow test.

`docs/DEVELOPMENT.md` has documented the symptom and the remedy for a while:
run with `HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1`. That is advice, and the
command a contributor actually types is `pytest`. Advice that only works when
remembered is the same shape of defect as a guard that asserts a correction
exists without looking at the claim, so this sets the variables itself.

It sets them ONLY when the model is already cached, which keeps the first run
on a new machine working: there, the download is the point, and forcing
offline would turn a one-time fetch into a hard error. After that first run the
suite never touches the network for this again.

Set ECHO_MEMORY_TEST_ALLOW_HUB=1 to opt out, for the case where the cached
model is suspected stale and a real hub check is what you want.

"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# The only model the suite needs; KNOWN_384 in ingestion/embeddings.py is the
# list this has to stay a member of.
_MODEL_DIR = "models--sentence-transformers--all-MiniLM-L6-v2"


def _hub_cache() -> Path:
    """Where huggingface_hub keeps downloaded models, honouring its own env."""
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"])
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _model_is_cached() -> bool:
    """A snapshot directory with something in it.

    Checked rather than assumed, because an interrupted download leaves the
    directory present and empty, and pinning offline against that turns a
    retryable fetch into a confusing failure.
    """
    snapshots = _hub_cache() / _MODEL_DIR / "snapshots"
    if not snapshots.is_dir():
        return False
    return any(any(d.iterdir()) for d in snapshots.iterdir() if d.is_dir())


_allow_hub = os.environ.get("ECHO_MEMORY_TEST_ALLOW_HUB", "") in ("1", "true", "yes")

if not _allow_hub and _model_is_cached():
    # setdefault, not assignment: an explicit value on the command line is
    # the operator saying something, and this should not overrule it.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")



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

