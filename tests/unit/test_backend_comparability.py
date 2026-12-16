

def test_a_hosted_backend_run_says_it_is_not_comparable():
    """The caveat ships in the JSON, not in a docstring.

    A comparison between the echo backend and a hosted one is confounded:
    the hosted service brings a model and an embedder it chose, and the echo
    backend calls no model and embeds locally with MiniLM. That is worth
    knowing, and knowing it in a comment is worth nothing - this repository
    has twice recorded a guard that asserted a correction existed while the
    wrong claim sat next to it unread.

    So the run payload carries it, and anyone who copies a number out of a
    results file copies the reason it cannot go in a table beside a vendor's.
    """
    from echo_memory.eval import external

    assert external.comparability("mem0") is not None
    assert external.comparability("zep") is not None
    assert external.comparability("echo-mem") is None

    # And the reason names both halves of the asymmetry, not just ours.
    reason = external.comparability("mem0")
    assert "model" in reason and "embed" in reason, reason
    assert "both ways" in reason, reason


def test_every_hosted_backend_is_declared_hosted():
    """A new hosted backend that forgets the set is the failure mode.

    `HOSTED_BACKENDS` is a hand-maintained list, which is the kind that goes
    stale silently. This pins it against the backends the registry can
    actually build, so adding a vendor adapter without classifying it fails
    here rather than in a published table.
    """
    from echo_memory.eval import external
    from echo_memory.eval.backends import registry

    known = set(getattr(registry, "BACKENDS", {}) or {})
    if not known:
        import pytest

        pytest.skip("registry exposes no BACKENDS mapping to pin against")

    unclassified = known - external.HOSTED_BACKENDS - {"echo-mem", "echo"}
    assert not unclassified, (
        f"these backends are neither the local one nor declared hosted, so a "
        f"run of them claims comparability it may not have: {sorted(unclassified)}"
    )
