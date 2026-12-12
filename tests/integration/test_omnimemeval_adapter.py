"""The OmniMemEval adapter's two configurations really are two systems.

The adapter lives at `benchmarks/omnimemeval/` and is copied into a clone of
the harness to run. It imports `base_client` from that clone, so this test
supplies a stand-in for the four helpers it uses; everything else under test
is our code.

What is pinned here is the claim the benchmark work rests on. Ingested as
turns, LoCoMo gives Echo Mem one relation type and 5,882 degree-1 leaves, so
no number from that shape describes the graph in either direction. Extraction
mode is the configuration we actually sell, and the difference has to be
demonstrable rather than asserted in a README.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

_ADAPTER = (
    Path(__file__).resolve().parents[2] / "benchmarks" / "omnimemeval" / "echomem_client.py"
)


def _load_adapter():
    """Import the adapter with a stand-in for the harness's base_client."""
    pkg = types.ModuleType("ome_stub")
    pkg.__path__ = []
    base = types.ModuleType("ome_stub.base_client")

    import os

    def env_str(name, default=None, *, strip=True):
        v = os.getenv(name, default)
        return v.strip() if (v is not None and strip) else v

    def env_int(name, default=0):
        raw = os.getenv(name)
        return int(raw) if raw else default

    def env_bool(name, default=False):
        raw = (os.getenv(name) or "").lower()
        return raw in ("1", "true", "yes", "y", "on") if raw else default

    def require_env(name):
        v = os.getenv(name, "")
        if not v:
            raise ValueError(f"{name} environment variable is not set")
        return v

    base.env_str, base.env_int = env_str, env_int
    base.env_bool, base.require_env = env_bool, require_env
    sys.modules["ome_stub"] = pkg
    sys.modules["ome_stub.base_client"] = base

    spec = importlib.util.spec_from_file_location("ome_stub.echomem_client", _ADAPTER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ome_stub.echomem_client"] = mod
    spec.loader.exec_module(mod)
    return mod


TURNS = [
    {"role": "caroline", "content": "I adopted a beagle called Rusty",
     "chat_time": "2026-03-04"},
    {"role": "caroline", "content": "Rusty hates the vet but loves the beach",
     "chat_time": "2026-05-02"},
]
LATER = [
    {"role": "caroline", "content": "I moved from Lisbon to Porto",
     "chat_time": "2026-04-11"},
]

_BATCHES = [
    {"facts": [
        {"subject": "Caroline", "object": "Rusty", "relation": "adopted",
         "fact": "Caroline adopted a beagle called Rusty.",
         "quote": "I adopted a beagle called Rusty"},
        {"subject": "Rusty", "object": "the beach", "relation": "loves",
         "fact": "Rusty loves the beach.",
         "quote": "Rusty hates the vet but loves the beach"},
    ]},
    {"facts": [
        {"subject": "Caroline", "object": "Porto", "relation": "moved_to",
         "fact": "Caroline moved to Porto.",
         "quote": "I moved from Lisbon to Porto"},
    ]},
]


def _degrees(conn, group_id):
    return dict(conn.execute(
        """SELECT n.name,
                  (SELECT count(*) FROM public.graph_edge e
                    WHERE e.start_id = n.node_id OR e.end_id = n.node_id)
             FROM public.graph_node n WHERE n.group_id = %s""",
        (group_id,),
    ).fetchall())


def _relation_types(conn, group_id):
    return {
        r[0] for r in conn.execute(
            "SELECT DISTINCT relation_type FROM public.graph_edge WHERE group_id = %s",
            (group_id,),
        ).fetchall()
    }


def test_verbatim_mode_builds_a_star_and_says_so(migrated_db, monkeypatch):
    """One relation type, and nothing above degree one but the speaker.

    This is not a defect to fix in the adapter - storing turns verbatim is the
    only honest way to run the write path without an agent - but it must be
    pinned, because a LoCoMo number from this shape gets read as a statement
    about Echo Mem's graph and it is not one.
    """
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.delenv("ECHOMEM_EXTRACT", raising=False)
    client = _load_adapter().EchoMemClient()
    client.add(TURNS, "star")

    group = "omnimemeval:star"
    assert _relation_types(client._conn, group) == {"said"}
    degrees = _degrees(client._conn, group)
    utterances = [d for name, d in degrees.items() if name.startswith("turn-")]
    assert utterances and set(utterances) == {1}, degrees
    assert client.ingest_report()["model_calls_at_write"] == 0


def test_extraction_mode_resolves_entities_across_separate_writes(
    migrated_db, monkeypatch,
):
    """The property the whole graph claim rests on, demonstrated.

    `Caroline` and `Rusty` are created by the first batch. The second batch
    names `Caroline` again, and must land on the SAME node rather than making
    a second one - that is what "two sessions resolve onto the same entity"
    means, and it is the only thing that gives a query anywhere to walk.

    Entities are deliberately not asserted new in this mode, so resolution
    runs. Deferrals are counted rather than raised, because `write_episode`
    returns successfully and stores nothing when it defers.
    """
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.setenv("ECHOMEM_EXTRACT", "1")
    monkeypatch.setenv("ECHO_MEMORY_LLM_API_KEY", "stub-key-no-call-is-made")
    monkeypatch.setenv("ECHO_MEMORY_LLM_MODEL", "gpt-4.1-mini")

    client = _load_adapter().EchoMemClient()
    calls = {"n": 0}

    def fake_complete(provider, system, prompt):
        batch = _BATCHES[min(calls["n"], len(_BATCHES) - 1)]
        calls["n"] += 1
        return json.dumps(batch)

    client._complete = fake_complete

    client.add(TURNS, "graph")
    client.add(LATER, "graph")

    group = "omnimemeval:graph"
    report = client.ingest_report()
    assert report["writes_deferred"] == 0, report
    assert report["facts_written"] == 3, report

    # Real semantics, not one catch-all edge.
    assert _relation_types(client._conn, group) == {"adopted", "loves", "moved_to"}

    degrees = _degrees(client._conn, group)
    # Named twice across two separate add() calls, so resolution must have
    # reused the node rather than creating a second Caroline.
    assert degrees.get("Caroline") == 2, degrees
    assert degrees.get("Rusty") == 2, degrees
    assert sum(1 for d in degrees.values() if d >= 2) >= 2, degrees


def test_the_two_modes_do_not_produce_the_same_store(migrated_db, monkeypatch):
    """Stated as a difference, because the README claims one.

    If these ever converge, the README's warning that a verbatim number must
    not be published as an extraction number has quietly become false, and
    this is where that is noticed.
    """
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.delenv("ECHOMEM_EXTRACT", raising=False)
    plain = _load_adapter().EchoMemClient()
    plain.add(TURNS, "cmp-verbatim")

    monkeypatch.setenv("ECHOMEM_EXTRACT", "1")
    monkeypatch.setenv("ECHO_MEMORY_LLM_API_KEY", "stub-key-no-call-is-made")
    monkeypatch.setenv("ECHO_MEMORY_LLM_MODEL", "gpt-4.1-mini")
    rich = _load_adapter().EchoMemClient()
    rich._complete = lambda p, s, pr: json.dumps(_BATCHES[0])
    rich.add(TURNS, "cmp-extracted")

    verbatim_rels = _relation_types(plain._conn, "omnimemeval:cmp-verbatim")
    extracted_rels = _relation_types(rich._conn, "omnimemeval:cmp-extracted")
    assert verbatim_rels == {"said"}
    assert extracted_rels != verbatim_rels, (
        "the two configurations produced the same relation vocabulary, so "
        "either extraction stopped working or verbatim started extracting"
    )
    assert len(extracted_rels) > len(verbatim_rels), (extracted_rels, verbatim_rels)


@pytest.mark.parametrize("missing", ["ECHO_MEMORY_LLM_API_KEY", "ECHO_MEMORY_LLM_MODEL"])
def test_extraction_refuses_half_a_provider(migrated_db, monkeypatch, missing):
    """Both or neither. A key with no model names nothing to call.

    Worth a test because the failure this prevents is the quiet one: an
    extraction run that silently falls back to storing turns would publish a
    verbatim number under an extraction label.
    """
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.setenv("ECHOMEM_EXTRACT", "1")
    monkeypatch.setenv("ECHO_MEMORY_LLM_API_KEY", "stub-key-no-call-is-made")
    monkeypatch.setenv("ECHO_MEMORY_LLM_MODEL", "gpt-4.1-mini")
    monkeypatch.delenv(missing, raising=False)

    # Named, not blind: a bare `Exception` here would be satisfied by an
    # ImportError and would pass while proving nothing about the guard.
    from echo_memory.cli.llm import ModelUnavailable

    with pytest.raises(ModelUnavailable):
        _load_adapter().EchoMemClient()
