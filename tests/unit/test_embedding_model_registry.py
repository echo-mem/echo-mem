"""The registry decides what a store can hold, so it is worth asserting.

These tests do not load a model. Every one of them is about the table and the
code that reads it, which is exactly the part that has to be right BEFORE a
few hundred megabytes are downloaded.
"""

from __future__ import annotations

import pytest

from echo_memory.cli import embedding_cmd
from echo_memory.ingestion.embeddings import (
    EMBEDDING_DIM,
    KNOWN_384,
    KNOWN_MODELS,
    MODEL_ENV,
    LocalEmbedder,
    configured_model,
    spec_for,
)


def test_every_model_declares_a_plausible_shape():
    for name, spec in KNOWN_MODELS.items():
        assert spec.dim in (384, 768, 1024), f"{name} has an unexpected width"
        assert spec.max_tokens >= 256, f"{name} claims a window below any real model"


def test_known_384_is_derived_rather_than_a_second_list():
    """The old name survives, and it has to keep meaning what it meant.

    It was a hand-maintained frozenset. It is now a view over the registry,
    and a view that drifts from its source is worse than either.
    """
    assert KNOWN_384 == {n for n, s in KNOWN_MODELS.items() if s.dim == EMBEDDING_DIM}
    assert "all-MiniLM-L6-v2" in KNOWN_384
    assert "BAAI/bge-base-en-v1.5" not in KNOWN_384


def test_an_unknown_name_is_refused_with_the_list():
    with pytest.raises(ValueError) as exc:
        spec_for("not-a-model")
    message = str(exc.value)
    assert "not-a-model" in message
    # The list has to be IN the error. A refusal that does not say what is
    # permitted sends the reader to the source, which is the failure this
    # whole table exists to avoid.
    assert "all-MiniLM-L6-v2" in message
    assert "embedding set" in message


def test_dimension_follows_the_configured_model(monkeypatch):
    """The regression this guards is the old class attribute.

    `dimension` was 384 whatever the model was, because it was assigned once
    at class definition. A 768-dimension model would have reported 384 to
    every caller that asked without loading anything.
    """
    monkeypatch.setenv(MODEL_ENV, "BAAI/bge-base-en-v1.5")
    assert LocalEmbedder().dimension == 768
    assert LocalEmbedder().max_tokens == 512

    monkeypatch.setenv(MODEL_ENV, "Qwen/Qwen3-Embedding-0.6B")
    assert LocalEmbedder().dimension == 1024

    monkeypatch.delenv(MODEL_ENV, raising=False)
    assert LocalEmbedder().dimension == EMBEDDING_DIM
    assert configured_model() == LocalEmbedder.DEFAULT_MODEL


def test_configured_model_ignores_whitespace(monkeypatch):
    monkeypatch.setenv(MODEL_ENV, "   ")
    assert configured_model() == LocalEmbedder.DEFAULT_MODEL


def _status(stored, running, width, facts=10, nodes=4):
    return {
        "stored": {"model": stored, "set_at": None, "reembedded_at": None},
        "running": running,
        "running_spec": KNOWN_MODELS.get(running),
        "widths": {
            "public.fact_embedding": width,
            "public.node_embedding": width,
        },
        "facts": facts,
        "nodes": nodes,
    }


def test_show_reports_a_model_mismatch_as_a_mismatch():
    out = embedding_cmd.render_status(
        _status("all-MiniLM-L6-v2", "BAAI/bge-small-en-v1.5", 384)
    )
    # Same width, different model: the insert succeeds and the ranking is
    # quietly worse. That is precisely the case a width check cannot see.
    assert "MISMATCH" in out
    assert "rank worse than either model alone" in out


def test_show_reports_a_width_mismatch_when_the_model_matches():
    out = embedding_cmd.render_status(
        _status("BAAI/bge-base-en-v1.5", "BAAI/bge-base-en-v1.5", 384)
    )
    assert "MISMATCH" in out
    assert "Writes will fail" in out


def test_show_is_quiet_when_everything_agrees():
    out = embedding_cmd.render_status(
        _status("all-MiniLM-L6-v2", "all-MiniLM-L6-v2", 384)
    )
    assert "MISMATCH" not in out
    assert "all-MiniLM-L6-v2" in out


def test_set_output_names_the_environment_variable():
    """A re-embed that nobody follows with the env var is a store that goes
    back to the old model on its next write."""
    out = embedding_cmd.render_set(
        {
            "model": "BAAI/bge-base-en-v1.5",
            "dim": 768,
            "max_tokens": 512,
            "facts": 120,
            "nodes": 30,
            "retired_without_vectors": 0,
        }
    )
    assert "ECHO_MEMORY_EMBEDDING_MODEL=BAAI/bge-base-en-v1.5" in out
    assert "768d" in out


def test_set_output_says_when_retired_facts_keep_no_vector():
    out = embedding_cmd.render_set(
        {
            "model": "BAAI/bge-base-en-v1.5",
            "dim": 768,
            "max_tokens": 512,
            "facts": 120,
            "nodes": 30,
            "retired_without_vectors": 7,
        }
    )
    assert "7 retired fact(s)" in out
