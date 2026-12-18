"""The JSON Schema `tools/list` publishes for write_episode's entities and facts.

Before #313 both arguments were `list[dict]`, so the schema an agent reads
said "array of objects" and nothing more: the required fields and the closed
sets for `confidence` and `causal_hint` lived only in the docstring, which a
client may truncate. An agent that builds calls from the schema guessed, and
was refused once per wrong guess.

This is a description, not a validator. `WithJsonSchema` replaces only what
the schema says; the value still arrives as plain dicts and `_validate` in
write_episode.py is still what refuses, in the `stored: false` shape a
caller can check. Validating here instead would answer a bad call with the
transport's error, the shape `_refused` exists to prevent, and would
silently drop keys the schema did not list.

Built from write_episode's own constants so the two cannot drift apart.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import WithJsonSchema

from echo_memory.ingestion.write_episode import (
    MAX_ENTITIES,
    MAX_FACTS,
    MAX_STRING_LEN,
    VALID_CAUSAL_HINTS,
    VALID_CONFIDENCE,
)

# Order is for the reader of the schema; sets have none of their own.
_ORDER = ("extracted", "inferred", "ambiguous")
_CONFIDENCE: list[str] = sorted(VALID_CONFIDENCE, key=lambda c: (c not in _ORDER, _ORDER.index(c) if c in _ORDER else 0, c))

ENTITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string", "minLength": 1, "maxLength": MAX_STRING_LEN,
            "description": "Unique within this call. Facts name it exactly.",
        },
        "type": {
            "type": "string",
            "description": 'Any short string ("tool", "person", "decision"); not an enum.',
        },
    },
    "required": ["name", "type"],
}

FACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "source": {"type": "string", "description": "Exactly an entities[].name."},
        "target": {"type": "string", "description": "Exactly an entities[].name."},
        "relation_type": {
            "type": "string",
            "description": (
                'Any short string ("uses", "decided"); not an enum. With source '
                "and target it is the fact's identity: a later call with the same "
                "three replaces the fact."
            ),
        },
        "fact": {
            "type": "string", "maxLength": MAX_STRING_LEN,
            "description": "The sentence to remember, standing alone.",
        },
        "confidence": {
            "type": "string", "enum": _CONFIDENCE,
            "description": "extracted: stated. inferred: deduced. ambiguous: uncertain.",
        },
        "causal_hint": {
            "anyOf": [
                {"type": "string", "enum": sorted(VALID_CAUSAL_HINTS)},
                {"type": "null"},
            ],
            "description": (
                "Only when the session said so; what trace_cause walks. "
                "Omit when merely associative."
            ),
        },
        "valid_from": {
            "type": "integer", "exclusiveMinimum": 0,
            "description": (
                "Unix seconds when this became true, if before now. Omit for now. "
                "Future values are refused."
            ),
        },
    },
    "required": ["source", "target", "relation_type", "fact", "confidence"],
}

Entities = Annotated[
    list[dict],
    WithJsonSchema({"type": "array", "items": ENTITY_SCHEMA, "maxItems": MAX_ENTITIES}),
]
Facts = Annotated[
    list[dict],
    WithJsonSchema({"type": "array", "items": FACT_SCHEMA, "maxItems": MAX_FACTS}),
]
