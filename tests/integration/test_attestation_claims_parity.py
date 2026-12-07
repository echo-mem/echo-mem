"""`claims_of` must feed the digest the same bytes after moving off AGE.

This file is stricter than the other parity oracles, and the reason is in
`attestation.claims_of`'s own docstring: "Getting it wrong does not fail a
test loudly; it reports every fact in every store as altered."

The digest is `sha256(canonical(claims_of(...)))`. Asserting that
verification still passes is not enough - it would pass if BOTH the stored
digest and the recomputed one moved together, which is exactly what happens
if a fact is re-attested during the change. So this asserts on the bytes fed
to the hash, not on the hash's verdict.

Three places the move could change those bytes, each tested:

1. `t_valid` arrives as TEXT from `->>` and as `bigint` from a column.
   `claims_of` casts it with `int()`, so both should reach the same number -
   but "should" is the word this file exists to remove.
2. `_decoded` maps the string "null" to None. That is correct for agtype,
   where an absent property reads as the four characters `null`. Against a
   text column it means a fact whose covered property is LITERALLY "null"
   also decodes to None. That quirk predates this change and the digest
   depends on it, so it must be preserved knowingly rather than tidied away.
3. `provenance ->> 'session_id'` goes from a nested agtype extraction to a
   nested jsonb one.

The AGE statement is held here verbatim. Once `attestation.py` is rewritten
its own copy is gone, and an oracle that imported the function would compare
the new query against itself.
"""

from __future__ import annotations

import json

from hash_embedder import HashEmbedder

from echo_memory import attestation
from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "claims-parity"

# Facts chosen to exercise the decode rather than the happy path: an absent
# causal_hint, a hint that is present, text with a quote in it, text with a
# newline, and one whose fact text is literally the four characters "null".
FACTS = [
    ("Alpha", "Beta", "led_to", "Alpha preceded Beta"),
    ("Gamma", "Delta", None, 'a fact with a " quote in it'),
    ("Epsilon", "Zeta", "caused_by", "a fact\nspanning two lines"),
    ("Eta", "Theta", None, "null"),
    ("Iota", "Kappa", "contradicts", "a fact with a ' apostrophe"),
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
            conn, GROUP, f"cl-{i}",
            [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
            [fact], {}, e, assume_new=True,
        )
    return e


def _edge_ids(conn):
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT edge_id FROM public.graph_edge WHERE group_id = %s ORDER BY edge_id",
            (GROUP,),
        ).fetchall()
    ]


def _age_claims_of(conn, edge_id: str) -> dict:
    """`attestation.claims_of` as it read AGE, frozen."""
    props = ", ".join(
        f'''(e.properties ->> '"{key}"'::agtype)''' for key in attestation.COVERED
    )
    row = conn.execute(
        f"""SELECT (a.properties ->> '"name"'::agtype),
                   (b.properties ->> '"name"'::agtype),
                   {props},
                   ((e.properties -> '"provenance"'::agtype)
                        ->> '"session_id"'::agtype)
              FROM {GRAPH}."FACT" e
              JOIN {GRAPH}."Node" a ON a.id = e.start_id
              JOIN {GRAPH}."Node" b ON b.id = e.end_id
             WHERE e.id = %s::graphid
               AND (e.properties ->> '"group_id"'::agtype) = %s""",
        (str(edge_id), GROUP),
    ).fetchone()
    assert row is not None, f"the frozen AGE reader found no fact {edge_id}"

    decoded = attestation._decoded
    source, target = decoded(row[0]), decoded(row[1])
    covered = dict(
        zip(attestation.COVERED, (decoded(v) for v in row[2:-1]), strict=True)
    )
    if covered.get("t_valid") is not None:
        covered["t_valid"] = int(covered["t_valid"])
    return {
        "group_id": GROUP,
        "source": source,
        "target": target,
        **covered,
        "session_id": decoded(row[-1]),
    }


def test_the_fixture_exercises_the_decode(migrated_db):
    """A happy-path fixture would make every assertion below meaningless."""
    with connect(migrated_db) as conn:
        _seed(conn)
        ids = _edge_ids(conn)
        assert len(ids) == len(FACTS), f"{len(ids)} edges from {len(FACTS)} facts"
        claims = [attestation.claims_of(conn, GROUP, e) for e in ids]
        assert any(c["causal_hint"] is None for c in claims), "no absent hint"
        assert any(c["causal_hint"] is not None for c in claims), "no present hint"
        assert any('"' in (c["fact"] or "") for c in claims), "no quote"
        assert any("\n" in (c["fact"] or "") for c in claims), "no newline"


def test_claims_are_identical_field_for_field(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        for edge_id in _edge_ids(conn):
            got = attestation.claims_of(conn, GROUP, edge_id)
            want = _age_claims_of(conn, edge_id)
            assert got == want, f"fact {edge_id}: {got!r} != {want!r}"


def test_the_canonical_bytes_are_identical(migrated_db):
    """The assertion that actually matters: same bytes into the hash.

    Equal dicts can still canonicalise differently if a value's TYPE changed -
    1762800000 and "1762800000" compare unequal in Python but a sloppier
    comparison might not catch an int that became a float, and json.dumps
    renders those differently.
    """
    with connect(migrated_db) as conn:
        _seed(conn)
        for edge_id in _edge_ids(conn):
            got = attestation.canonical(attestation.claims_of(conn, GROUP, edge_id))
            want = attestation.canonical(_age_claims_of(conn, edge_id))
            assert got == want, (
                f"fact {edge_id} canonicalises differently:\n  new: {got!r}\n  age: {want!r}"
            )


def test_t_valid_is_an_int_not_a_string(migrated_db):
    """Pinned separately because it is the one field whose SOURCE type
    changed - text out of `->>`, bigint out of a column - and a digest over
    "1762800000" is not a digest over 1762800000."""
    with connect(migrated_db) as conn:
        _seed(conn)
        for edge_id in _edge_ids(conn):
            claims = attestation.claims_of(conn, GROUP, edge_id)
            assert isinstance(claims["t_valid"], int), (
                f"t_valid is {type(claims['t_valid']).__name__}: {claims['t_valid']!r}"
            )
            assert not isinstance(claims["t_valid"], bool)


def test_a_fact_whose_text_is_literally_null_still_decodes_to_none(migrated_db):
    """A quirk, preserved deliberately.

    `_decoded` turns the string "null" into None because that is how agtype
    renders an absent property. A fact whose text IS the four characters
    `null` therefore decodes to None as well, on both readers. That is
    arguably wrong, and changing it would alter the digest of every such fact
    in every store - so it is pinned rather than fixed, and whoever fixes it
    has to re-attest.
    """
    with connect(migrated_db) as conn:
        _seed(conn)
        for edge_id in _edge_ids(conn):
            got = attestation.claims_of(conn, GROUP, edge_id)
            want = _age_claims_of(conn, edge_id)
            if want["fact"] is None:
                assert got["fact"] is None, "the two readers disagree about `null`"
                break
        else:
            raise AssertionError(
                'no fact decoded to None; the "null" fixture row is not exercising this'
            )


def test_verification_still_passes_end_to_end(migrated_db):
    """Weaker than the byte comparison above, and kept because it is what a
    user actually runs."""
    with connect(migrated_db) as conn:
        _seed(conn)
        report = attestation.report(conn, GROUP)
        assert not report.altered, report.altered
        assert report.n_attested > 0, "nothing was attested"
        _ = json.dumps  # keep the import honest
