"""`bundle.live_facts` must export the same rows after moving off AGE.

A bundle's manifest carries a digest over the facts blob, so a row whose
VALUE or whose TYPE changed is a different export: `canonical` renders 17
and "17" differently, and a recipient verifying a manifest against a blob
built by the other reader would see a mismatch it cannot explain.

Three places the move could change those bytes:

1. `provenance` was an agtype map decoded with `json.loads(str(...))` and is
   now a jsonb column psycopg hands back as a dict.
2. `causal_hint` absent is agtype `null` through Cypher and SQL NULL from a
   column; the old `_value` mapped both to None and the new path has nothing
   to map.
3. `t_valid` was a JSON number out of `json.loads` and is a bigint column.
   Both should be int, which is the point of saying so here.

The Cypher statement and its decoder are held verbatim rather than imported,
because `bundle._value` went with the statement that needed it and an oracle
that imported the function would compare the new query against itself.
"""

from __future__ import annotations

import json

from hash_embedder import HashEmbedder

from echo_memory.exchange import bundle
from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "bundle-parity"

# Chosen to break a naive decoder rather than to pass: an absent hint, a
# present one, an embedded quote, an embedded newline, and a fact whose text
# is the four characters that agtype renders a missing property as.
FACTS = [
    ("Alpha", "Beta", "led_to", "Alpha preceded Beta"),
    ("Gamma", "Delta", None, 'a fact with a " quote in it'),
    ("Epsilon", "Zeta", "caused_by", "a fact\nspanning two lines"),
    ("Eta", "Theta", None, "null"),
]


def _seed(conn):
    e = HashEmbedder()
    for i, (src, tgt, hint, text) in enumerate(FACTS):
        fact: dict = {
            "source": src, "target": tgt, "relation_type": "relates_to",
            "confidence": "extracted", "fact": text,
        }
        if hint is not None:
            fact["causal_hint"] = hint
        write_episode(
            conn, GROUP, f"bp-{i}",
            [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
            [fact], {}, e, assume_new=True,
        )


def _frozen_value(raw):
    """`bundle._value` as it was, frozen beside the statement it served."""
    if raw is None or str(raw) == "null":
        return None
    return json.loads(str(raw))


def _age_live_facts(conn, group_id: str) -> list[dict]:
    """`bundle.live_facts` as it read AGE, frozen."""
    rows = conn.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH (a)-[e:FACT]->(b)
            WHERE e.group_id = $gid AND e.t_invalid IS NULL
            RETURN id(e), e.relation_type, e.fact, e.confidence, e.causal_hint,
                   e.t_valid, a.name, b.name, a.type, b.type, e.provenance,
                   e.agent_id
        $$, %s) AS (origin_fact_id agtype, relation_type agtype, fact agtype,
                     confidence agtype, causal_hint agtype, t_valid agtype,
                     source agtype, target agtype, source_type agtype,
                     target_type agtype, provenance agtype, agent_id agtype)""",
        (json.dumps({"gid": group_id}),),
    ).fetchall()
    out = []
    for row in rows:
        values = [_frozen_value(x) for x in row]
        fact = dict(zip((*bundle.FACT_FIELDS, "agent_id"), values, strict=True))
        fact["origin_fact_id"] = str(fact["origin_fact_id"])
        out.append(fact)
    return sorted(out, key=lambda f: int(f["origin_fact_id"]))


def test_the_fixture_exercises_the_decode(migrated_db):
    """A happy-path fixture would make every assertion below meaningless."""
    with connect(migrated_db) as conn:
        _seed(conn)
        facts = bundle.live_facts(conn, GROUP)
    assert len(facts) == len(FACTS), f"{len(facts)} facts from {len(FACTS)}"
    assert any(f["causal_hint"] is None for f in facts), "no absent hint"
    assert any(f["causal_hint"] is not None for f in facts), "no present hint"
    assert any('"' in (f["fact"] or "") for f in facts), "no embedded quote"
    assert any("\n" in (f["fact"] or "") for f in facts), "no embedded newline"
    assert all(isinstance(f["provenance"], dict) for f in facts), "no map"


def test_the_rows_are_identical_field_for_field(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        got = bundle.live_facts(conn, GROUP)
        want = _age_live_facts(conn, GROUP)
    assert got == want, f"\n  new: {got!r}\n  age: {want!r}"


def test_the_canonical_bytes_are_identical(migrated_db):
    """The assertion that matters, because a manifest digest covers these
    bytes. Equal dicts can still canonicalise differently if a value's TYPE
    changed, and `canonical` is what the digest is taken over."""
    with connect(migrated_db) as conn:
        _seed(conn)
        got = bundle.canonical({"facts": bundle.live_facts(conn, GROUP)})
        want = bundle.canonical({"facts": _age_live_facts(conn, GROUP)})
    assert got == want, f"\n  new: {got!r}\n  age: {want!r}"


def test_t_valid_is_an_int_and_the_id_is_a_str(migrated_db):
    """Pinned separately: t_valid went from a JSON number to a bigint column,
    and origin_fact_id is deliberately a string because a JSON number large
    enough to lose precision in a 53 bit float is a silent id corruption."""
    with connect(migrated_db) as conn:
        _seed(conn)
        for f in bundle.live_facts(conn, GROUP):
            assert isinstance(f["t_valid"], int), type(f["t_valid"]).__name__
            assert not isinstance(f["t_valid"], bool)
            assert isinstance(f["origin_fact_id"], str), f["origin_fact_id"]
