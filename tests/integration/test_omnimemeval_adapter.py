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

_ADAPTER = Path(__file__).resolve().parents[2] / "benchmarks" / "omnimemeval" / "echomem_client.py"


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
    {"role": "caroline", "content": "I adopted a beagle called Rusty", "chat_time": "2026-03-04"},
    {
        "role": "caroline",
        "content": "Rusty hates the vet but loves the beach",
        "chat_time": "2026-05-02",
    },
]
LATER = [
    {"role": "caroline", "content": "I moved from Lisbon to Porto", "chat_time": "2026-04-11"},
]

_BATCHES = [
    {
        "facts": [
            {
                "subject": "Caroline",
                "object": "Rusty",
                "relation": "adopted",
                "fact": "Caroline adopted a beagle called Rusty.",
                "quote": "I adopted a beagle called Rusty",
            },
            {
                "subject": "Rusty",
                "object": "the beach",
                "relation": "loves",
                "fact": "Rusty loves the beach.",
                "quote": "Rusty hates the vet but loves the beach",
            },
        ]
    },
    {
        "facts": [
            {
                "subject": "Caroline",
                "object": "Porto",
                "relation": "moved_to",
                "fact": "Caroline moved to Porto.",
                "quote": "I moved from Lisbon to Porto",
            },
        ]
    },
]


def _degrees(conn, group_id):
    return dict(
        conn.execute(
            """SELECT n.name,
                  (SELECT count(*) FROM public.graph_edge e
                    WHERE e.start_id = n.node_id OR e.end_id = n.node_id)
             FROM public.graph_node n WHERE n.group_id = %s""",
            (group_id,),
        ).fetchall()
    )


def _relation_types(conn, group_id):
    return {
        r[0]
        for r in conn.execute(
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
    report = client.ingest_report()
    assert report["mode"] == "verbatim" and "spend" not in report


def _extracting(monkeypatch, migrated_db, tmp_path, cap="5"):
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.setenv("ECHOMEM_EXTRACT", "1")
    monkeypatch.setenv("ECHOMEM_EXTRACT_API_KEY", "stub-key-no-call-is-made")
    monkeypatch.setenv("ECHOMEM_MAX_SPEND_USD", cap)
    monkeypatch.setenv("ECHOMEM_SPEND_LEDGER", str(tmp_path / "spend.json"))
    return _load_adapter().EchoMemClient()


def _scripted(batches, tokens=(1000, 200)):
    calls = {"n": 0}

    def complete(system, prompt):
        batch = batches[min(calls["n"], len(batches) - 1)]
        calls["n"] += 1
        return json.dumps(batch), tokens[0], tokens[1]

    return complete, calls


def test_extraction_mode_resolves_entities_across_separate_writes(
    migrated_db,
    monkeypatch,
    tmp_path,
):
    """The property the whole graph claim rests on, demonstrated.

    `Caroline` and `Rusty` are created by the first session. The second
    names `Caroline` again, and must land on the SAME node rather than making
    a second one - that is what "two sessions resolve onto the same entity"
    means, and it is the only thing that gives a query anywhere to walk.
    """
    client = _extracting(monkeypatch, migrated_db, tmp_path)
    client._complete, _ = _scripted(_BATCHES)

    client.add(TURNS, "graph")
    client.add(LATER, "graph")

    group = "omnimemeval:graph"
    report = client.ingest_report()
    assert report["writes_deferred"] == 0, report
    assert report["writes_refused"] == 0, report
    assert report["facts_written"] == 3, report

    # Real semantics, not one catch-all edge.
    assert _relation_types(client._conn, group) == {"adopted", "loves", "moved_to"}

    degrees = _degrees(client._conn, group)
    assert degrees.get("Caroline") == 2, degrees
    assert degrees.get("Rusty") == 2, degrees


def test_the_two_modes_do_not_produce_the_same_store(migrated_db, monkeypatch, tmp_path):
    """Stated as a difference, because the README claims one."""
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.delenv("ECHOMEM_EXTRACT", raising=False)
    plain = _load_adapter().EchoMemClient()
    plain.add(TURNS, "cmp-verbatim")

    rich = _extracting(monkeypatch, migrated_db, tmp_path)
    rich._complete, _ = _scripted([_BATCHES[0]])
    rich.add(TURNS, "cmp-extracted")

    verbatim_rels = _relation_types(plain._conn, "omnimemeval:cmp-verbatim")
    extracted_rels = _relation_types(rich._conn, "omnimemeval:cmp-extracted")
    assert verbatim_rels == {"said"}
    assert len(extracted_rels) > len(verbatim_rels), (extracted_rels, verbatim_rels)


@pytest.mark.parametrize("missing", ["ECHOMEM_EXTRACT_API_KEY", "ECHOMEM_MAX_SPEND_USD"])
def test_extraction_refuses_to_start_without_a_key_or_a_cap(
    migrated_db,
    monkeypatch,
    tmp_path,
    missing,
):
    """An extraction run that silently fell back to storing turns would
    publish a verbatim number under an extraction label; one with no cap
    could spend without limit."""
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.setenv("ECHOMEM_EXTRACT", "1")
    monkeypatch.setenv("ECHOMEM_EXTRACT_API_KEY", "stub")
    monkeypatch.setenv("ECHOMEM_MAX_SPEND_USD", "1")
    monkeypatch.delenv("ANSWER_API_KEY", raising=False)
    monkeypatch.delenv(missing, raising=False)
    with pytest.raises(ValueError, match="API_KEY" if "KEY" in missing else "MAX_SPEND"):
        _load_adapter().EchoMemClient()


def test_the_spend_cap_stops_the_run_before_the_next_call(migrated_db, monkeypatch, tmp_path):
    """1M input tokens of gpt-4.1-mini is $0.40. With a $0.50 cap the second
    call is still made ($0.40 spent is under the cap), which takes the run to
    $0.80; the third is refused before it is made. The overshoot is bounded
    by one call."""
    client = _extracting(monkeypatch, migrated_db, tmp_path, cap="0.50")
    client._complete, calls = _scripted(_BATCHES, tokens=(1_000_000, 0))
    mod = sys.modules["ome_stub.echomem_client"]

    client.add(TURNS, "capped")
    client.add(LATER, "capped")
    with pytest.raises(mod.SpendCapReached):
        client.add(LATER, "capped")

    assert calls["n"] == 2, "the call that crossed the cap is the last one made"
    ledger = json.loads((tmp_path / "spend.json").read_text())
    assert ledger["calls"] == 2 and ledger["usd"] == pytest.approx(0.80)


def test_facts_sharing_an_identity_are_joined_not_lost(migrated_db, monkeypatch, tmp_path):
    """Two facts with one (subject, object, relation) in one session: before
    engine 0.8.1 one silently replaced the other, after it the call is
    refused. The adapter joins them so both sentences are stored."""
    client = _extracting(monkeypatch, migrated_db, tmp_path)
    client._complete, _ = _scripted(
        [
            {
                "facts": [
                    {
                        "subject": "Melanie",
                        "object": "pottery",
                        "relation": "likes",
                        "fact": "Melanie likes pottery.",
                    },
                    {
                        "subject": "Melanie",
                        "object": "pottery",
                        "relation": "likes",
                        "fact": "Melanie took a pottery class in July 2023.",
                    },
                ]
            }
        ]
    )
    client.add(TURNS, "joined")

    texts = [
        r[0]
        for r in client._conn.execute(
            "SELECT fact FROM public.graph_edge WHERE group_id = %s AND t_invalid IS NULL",
            ("omnimemeval:joined",),
        ).fetchall()
    ]
    assert len(texts) == 1
    assert "likes pottery" in texts[0] and "July 2023" in texts[0]
    assert texts[0].startswith("[2026-03-04]"), "the session date rides in the text"


def test_episodes_respect_the_entity_cap():
    mod = _load_adapter()
    facts = [
        {
            "subject": "User",
            "object": f"thing {i}",
            "relation": "owns",
            "fact": f"The user owns thing {i}.",
        }
        for i in range(120)
    ]
    episodes = mod.episodes_from(facts, None, max_entities=50)
    assert all(len(ents) <= 50 for ents, _ in episodes)
    assert sum(len(batch) for _, batch in episodes) == 120
    for ents, batch in episodes:
        names = {e["name"] for e in ents}
        assert all(f["source"] in names and f["target"] in names for f in batch)


def test_verbatim_keeps_every_session(migrated_db, monkeypatch):
    """Turn nodes were named turn-0, turn-1... per add() call, so the first
    turn of the second session resolved onto the first session's and
    replaced it."""
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.delenv("ECHOMEM_EXTRACT", raising=False)
    client = _load_adapter().EchoMemClient()
    client.add([dict(t) for t in TURNS], "sessions")
    client.add([dict(t) for t in LATER], "sessions")
    live = client._conn.execute(
        "SELECT count(*) FROM public.graph_edge WHERE group_id = %s AND t_invalid IS NULL",
        ("omnimemeval:sessions",),
    ).fetchone()[0]
    assert live == 3


def _verbatim(migrated_db, monkeypatch):
    monkeypatch.setenv("ECHO_MEMORY_DATABASE_URL", migrated_db)
    monkeypatch.delenv("ECHOMEM_EXTRACT", raising=False)
    return _load_adapter().EchoMemClient()


def test_verbatim_splits_a_turn_over_the_fact_limit(migrated_db, monkeypatch):
    """A 9,000-character turn is stored as parts, not refused."""
    client = _verbatim(migrated_db, monkeypatch)
    long_turn = " ".join(["word"] * 1800)  # 8,999 characters
    client.add(
        [
            {"role": "assistant", "name": "assistant", "content": long_turn},
            {"role": "user", "name": "Ann", "content": "short"},
        ],
        "split-user",
    )
    report = client.ingest_report()
    assert report["turns_split"] == 1
    assert report["facts_written"] == 4  # three parts plus the short turn
    assert report["writes_refused"] == 0
    found = client.search("word word word", "split-user", 10)
    assert "(part 1/3)" in found and "(part 3/3)" in found


def test_split_text_never_exceeds_the_limit():
    _split_text = _load_adapter()._split_text

    text = "x" * 50 + " " + ("abc " * 3000)
    parts = _split_text(text, 1000)
    assert all(len(p) <= 1000 for p in parts)
    assert " ".join(parts).split() == text.split()


def test_a_closed_connection_is_reopened_once(migrated_db, monkeypatch):
    client = _verbatim(migrated_db, monkeypatch)
    client.add([{"role": "user", "name": "Ann", "content": "I moved to Pune"}], "rc-user")
    client._conn.close()
    assert "Pune" in client.search("where did Ann move", "rc-user", 5)
    assert client.ingest_report()["reconnects"] == 1


def test_agentic_search_runs_the_models_queries_and_returns_every_fact(
    migrated_db, monkeypatch, tmp_path
):
    """The model's own queries are run, results are unioned, and the loop stops
    at DONE; a second store version is read through the scope rewrite."""
    writer = _verbatim(migrated_db, monkeypatch)
    writer.add(
        [
            {"role": "user", "name": "Ann", "content": "I adopted a beagle called Rusty"},
            {"role": "user", "name": "Ann", "content": "I moved from Lisbon to Porto"},
        ],
        "ag_v1",
    )
    monkeypatch.setenv("ECHOMEM_AGENTIC_ROUNDS", "3")
    monkeypatch.setenv("ANSWER_API_KEY", "test-key")
    monkeypatch.setenv("ECHOMEM_MAX_SPEND_USD", "1")
    monkeypatch.setenv("ECHOMEM_SPEND_LEDGER", str(tmp_path / "spend.json"))
    monkeypatch.setenv("ECHOMEM_SCOPE_REWRITE", "ag_v2=ag_v1")
    reader = _load_adapter().EchoMemClient()
    script = [["beagle"], ["Porto"], []]
    seen = []

    def chat(messages, tools):
        seen.append([m["role"] for m in messages])
        queries = script[len(seen) - 1]
        msg = {"role": "assistant", "content": "" if queries else "DONE"}
        if queries:
            msg["tool_calls"] = [
                {
                    "id": f"c{len(seen)}{i}",
                    "type": "function",
                    "function": {"name": "search", "arguments": json.dumps({"query": q})},
                }
                for i, q in enumerate(queries)
            ]
        return msg, 100, 10

    reader._agent_chat = chat
    found = reader.search("Where does Ann live and what is her dog called?", "ag_v2", 20)
    assert "Rusty" in found and "Porto" in found
    assert len(found.splitlines()) == len(set(found.splitlines()))
    assert len(seen) == 3  # two searches, then DONE
    assert seen[-1].count("tool") == 2
    report = reader.ingest_report()
    assert report["search_calls"] == 2
    assert json.loads((tmp_path / "spend.json").read_text())["calls"] == 3


def test_a_turn_needing_more_parts_than_one_call_carries_is_written_in_several(
    migrated_db, monkeypatch
):
    """Full BEAM has a 452,000-character turn: 82 parts against 49 per call."""
    client = _verbatim(migrated_db, monkeypatch)
    huge = " ".join(["word"] * 60_000)  # ~300,000 characters, ~80 parts
    client.add([{"role": "assistant", "name": "assistant", "content": huge}], "huge-user")
    report = client.ingest_report()
    parts = len(_load_adapter()._split_text(huge, 4000 - 16))
    assert parts > 49
    assert report["facts_written"] == parts
    assert report["episodes_written"] == 1


def _interleaved(client):
    """Scope wa's three turns, with another scope written between them, so
    the edge ids of wa are not contiguous."""
    client.add(
        [{"role": "user", "name": "Ann", "content": "Where should I travel this spring?"}], "wa"
    )
    client.add(
        [{"role": "user", "name": "Bo", "content": "Bo's secret: the vault code is 4417"}], "wb"
    )
    client.add(
        [{"role": "assistant", "name": "Guide", "content": "Go to Kyoto for the cherry blossoms"}],
        "wa",
    )
    client.add([{"role": "user", "name": "Ann", "content": "My cat only eats tuna"}], "wa")


def test_widening_adds_the_turn_said_next_and_nothing_from_another_scope(migrated_db, monkeypatch):
    monkeypatch.setenv("ECHOMEM_WIDEN", "1")
    client = _verbatim(migrated_db, monkeypatch)
    _interleaved(client)
    found = client.search("where should I travel this spring", "wa", 1).split("\n")
    assert found[0] == "Where should I travel this spring?"
    assert "Go to Kyoto for the cherry blossoms" in found
    assert not any("vault" in f for f in found)
    assert client.ingest_report()["widen"] == 1


def test_without_widening_top_k_is_exactly_what_is_returned(migrated_db, monkeypatch):
    monkeypatch.delenv("ECHOMEM_WIDEN", raising=False)
    monkeypatch.delenv("ECHOMEM_ORDER", raising=False)
    client = _verbatim(migrated_db, monkeypatch)
    _interleaved(client)
    found = client.search("where should I travel this spring", "wa", 1).split("\n")
    assert found == ["Where should I travel this spring?"]


def test_transcript_order_returns_facts_in_the_order_they_were_said(migrated_db, monkeypatch):
    monkeypatch.setenv("ECHOMEM_ORDER", "transcript")
    client = _verbatim(migrated_db, monkeypatch)
    _interleaved(client)
    found = client.search("cat tuna Kyoto travel spring", "wa", 3).split("\n")
    said = [
        "Where should I travel this spring?",
        "Go to Kyoto for the cherry blossoms",
        "My cat only eats tuna",
    ]
    assert sorted(found) == sorted(said)
    assert found == said


def test_an_unknown_order_is_refused(migrated_db, monkeypatch):
    monkeypatch.setenv("ECHOMEM_ORDER", "random")
    with pytest.raises(ValueError, match="ECHOMEM_ORDER"):
        _verbatim(migrated_db, monkeypatch)
