"""write_episode's input schema says what an entity and a fact are (#313).

Before, both were `list[dict]` and the published schema said "array of
objects". These tests read the schema an MCP client actually receives.
"""

from __future__ import annotations

from echo_memory import server
from echo_memory.ingestion.write_episode import (
    MAX_ENTITIES,
    MAX_FACTS,
    VALID_CAUSAL_HINTS,
    VALID_CONFIDENCE,
    _validate,
)


def _properties():
    tool = {t.name: t for t in server.server._tool_manager.list_tools()}["write_episode"]
    return tool.parameters["properties"]


def test_an_entity_lists_its_required_fields():
    entities = _properties()["entities"]
    assert entities["type"] == "array"
    assert entities["maxItems"] == MAX_ENTITIES
    assert set(entities["items"]["required"]) == {"name", "type"}


def test_a_fact_lists_its_required_fields_and_the_closed_sets():
    facts = _properties()["facts"]
    assert facts["maxItems"] == MAX_FACTS
    item = facts["items"]
    assert set(item["required"]) == {"source", "target", "relation_type", "fact", "confidence"}
    assert set(item["properties"]["confidence"]["enum"]) == VALID_CONFIDENCE
    hint = item["properties"]["causal_hint"]["anyOf"]
    assert set(hint[0]["enum"]) == VALID_CAUSAL_HINTS
    assert item["properties"]["valid_from"]["type"] == "integer"


def test_every_optional_key_the_schema_names_is_one_the_validator_accepts():
    """The schema must not advertise a key `_validate` refuses, and must not
    call required what `_validate` lets through absent."""
    item = _properties()["facts"]["items"]
    fact = {"source": "A", "target": "B", "relation_type": "r", "fact": "f",
            "confidence": "extracted", "causal_hint": None, "valid_from": 1}
    assert set(fact) == set(item["properties"])
    _validate([{"name": "A", "type": "t"}, {"name": "B", "type": "t"}], [fact])


def test_the_schema_describes_and_does_not_validate():
    """A bad value must still reach `_validate`, which answers in the
    `stored: false` shape. If the transport validated against the schema, a
    wrong confidence would come back as a transport error instead."""
    tool = {t.name: t for t in server.server._tool_manager.list_tools()}["write_episode"]
    bad = {"source": "A", "target": "B", "relation_type": "r", "fact": "f",
           "confidence": 0.9, "extra_key": True}
    model = tool.fn_metadata.arg_model.model_validate(
        {"scope": "s", "session_id": "x", "entities": [{"name": "A"}], "facts": [bad]}
    )
    assert model.facts == [bad]
