"""The examples in each package README have to run.

A README is the first thing an outside adopter executes, and these two
packages exist to be adopted outside this repository. An example that no
longer matches the API is worse than no example: it costs a stranger an hour
and tells them the project does not run its own documentation.

The first draft of both READMEs failed this. `echo_graph`'s example called
`g.step(...)`, a method that has never existed - the real one is
`neighbours()` - and both used `with ScopeIndex.open(...)` directly, which
breaks on the ordinary case where a scope has no segment yet and `open()`
returns None rather than raising.

These mirror the README code rather than parsing it out of the markdown.
Extracting fenced blocks looks tighter and fails for reasons that have
nothing to do with the API.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from echo_graph import HINT_NONE, ScopeGraph, publish_graph
from echo_index import ScopeIndex, publish
from echo_segment import T_OPEN

README_INDEX = Path(__file__).resolve().parents[2] / "src" / "echo_index" / "README.md"
README_GRAPH = Path(__file__).resolve().parents[2] / "src" / "echo_graph" / "README.md"


def test_the_echo_index_readme_example_runs(tmp_path):
    n, dim = 1000, 384
    rng = np.random.default_rng(3)
    vectors = rng.random((n, dim), dtype=np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)

    publish(
        tmp_path,
        "tenant-42",
        vectors=vectors,
        edge_ids=np.arange(n, dtype=np.int64),
        t_valid=np.ones(n, dtype=np.int64),
        t_invalid=np.full(n, 2**63 - 1, dtype=np.int64),
        conf=np.full(n, 1.0, dtype=np.float32),
        watermark=0,
    )

    idx = ScopeIndex.open(tmp_path, "tenant-42")
    assert idx is not None
    with idx:
        hits = idx.search(vectors[7], limit=10)
    assert len(hits) == 10
    # A vector is its own nearest neighbour, which also proves the scan is
    # reading the data it published rather than something adjacent.
    assert hits[0].edge_id == 7, hits[0]
    assert hits[0].score == max(h.score for h in hits)


def test_the_echo_graph_readme_example_runs(tmp_path):
    publish_graph(
        tmp_path,
        "tenant-42",
        node_ids=np.asarray([10, 11, 12], dtype=np.int64),
        edge_ids=np.asarray([100, 101], dtype=np.int64),
        src=np.asarray([0, 1], dtype=np.int32),
        dst=np.asarray([1, 2], dtype=np.int32),
        t_valid=np.ones(2, dtype=np.int64),
        t_invalid=np.full(2, T_OPEN, dtype=np.int64),
        hint=np.full(2, HINT_NONE, dtype=np.int8),
        conf=np.full(2, 0.9, dtype=np.float32),
    )

    g = ScopeGraph.open(tmp_path, "tenant-42")
    assert g is not None
    with g:
        # 11 sits between 10 and 12, and incidence is undirected, so a hop
        # from the middle reaches both.
        assert g.neighbours([11], as_of=10**9) == [10, 12]
        assert g.incident_edges([11], as_of=10**9) == [100, 101]


def test_open_returns_none_for_a_scope_with_no_segment(tmp_path):
    """The README says so for both, and a caller that gets this wrong fails
    on every new scope rather than on an edge case."""
    assert ScopeIndex.open(tmp_path, "never-built") is None
    assert ScopeGraph.open(tmp_path, "never-built") is None


def test_the_readmes_do_not_claim_to_be_a_drop_in_replacement(tmp_path):
    """The claim that invites someone to lose data.

    "Drop-in replacement for pgvector" reads as "store your vectors here".
    These are derived structures over a system of record that stays
    authoritative, and the measured numbers are strong enough without the
    overclaim.
    """
    # The phrase itself is allowed, because the honest thing to write is
    # "this is NOT a drop-in replacement". What is banned is the affirmative
    # claim, so this looks for the claim rather than for the words.
    # Each pattern must not also match the negated sentence. "a drop-in
    # replacement for pgvector" does match "not a drop-in replacement for
    # pgvector", which is how the first version of this test failed against
    # a README that says exactly the right thing.
    claims = (
        "is a drop-in replacement",
        "is a drop in replacement",
        "as a drop-in replacement for",
    )
    for readme in (README_INDEX, README_GRAPH):
        text = readme.read_text().lower()
        for claim in claims:
            assert claim not in text, (
                f"{readme.name} claims to be a drop-in replacement ({claim!r}). It is not, and "
                "that phrasing is what leads somebody to treat a derived segment as primary "
                "storage and lose data."
            )
        assert "never a backup" in text or "does not take writes" in text, (
            f"{readme.name} must state its central limit near the top: a segment is derived "
            "and this is not where your data lives."
        )
