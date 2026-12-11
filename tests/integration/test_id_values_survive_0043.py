"""Migration 0043 changes a type and must not change a value.

`fact_id` is public API. Customers hold them, `echo-memory why` takes one,
and `audit_entry.affected_edge_ids` and `read_event.returned_fact_ids` are
history nobody may rewrite. The migration's whole safety argument is that
`graphid` is an int64 and `::text::bigint` carries the integer across rather
than regenerating it.

That argument is worth testing rather than asserting, because the failure
would be silent: every id would still be an id, every query would still run,
and only a customer holding an old one would ever find out.

The attestation check is the sharpest of these. `claims_of` feeds
`canonical()` feeds `digest()`, and the edge id is among the values hashed.
If the integer moved, every digest in the store would stop verifying at once.
"""

from __future__ import annotations

import subprocess
import sys

from conftest import REPO_ROOT, _alembic  # noqa: F401  (fixture plumbing)
from hash_embedder import HashEmbedder

from echo_memory import attestation
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "ids-survive"


def _seed(conn):
    e = HashEmbedder()
    for i, (a, b) in enumerate([("Alpha", "Beta"), ("Beta", "Gamma"), ("Gamma", "Delta")]):
        write_episode(
            conn, GROUP, f"s{i}",
            [{"name": a, "type": "event"}, {"name": b, "type": "outcome"}],
            [{"source": a, "target": b, "relation_type": "caused",
              "confidence": "extracted", "causal_hint": "led_to",
              "fact": f"{a} -> {b}"}],
            {}, e, assume_new=True,
        )
    return e


def _snapshot(conn):
    """Every id the migration touches, as text, so the comparison is on the
    digits rather than on whatever type they currently are."""
    q = {
        "fact_embedding": "SELECT edge_id::text FROM public.fact_embedding ORDER BY 1",
        "node_embedding": "SELECT node_id::text FROM public.node_embedding ORDER BY 1",
        "attestation": "SELECT edge_id::text FROM public.fact_attestation ORDER BY 1",
        "audit_scalar": (
            "SELECT affected_node_id::text FROM public.audit_entry "
            " WHERE affected_node_id IS NOT NULL ORDER BY 1"
        ),
        "audit_array": (
            "SELECT array_to_string(affected_edge_ids, ',') FROM public.audit_entry "
            " WHERE cardinality(affected_edge_ids) > 0 ORDER BY 1"
        ),
    }
    return {k: [r[0] for r in conn.execute(v).fetchall()] for k, v in q.items()}


def _alembic_to(url: str, target: str) -> None:
    import os

    env = {**os.environ, "ECHO_MEMORY_DATABASE_URL": url}
    subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade" if target != "head" else "upgrade", target],
        cwd=REPO_ROOT, env=env, check=True, capture_output=True,
    )


def test_every_id_is_identical_after_a_round_trip(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        before = _snapshot(conn)

    assert before["fact_embedding"], "nothing was seeded; this test would prove nothing"

    # graphid again, then bigint again. A conversion that lost or reordered
    # anything shows up on the way back.
    _alembic_to(migrated_db, "0042")
    _alembic_to(migrated_db, "head")

    with connect(migrated_db) as conn:
        after = _snapshot(conn)

    assert after == before, (
        "an id changed across the type round trip. Values must survive, because fact_id is "
        "public API and audit_entry is history nobody may rewrite."
    )


def test_attestation_still_verifies_after_the_round_trip(migrated_db):
    """The sharpest check: the digest covers the id, so a moved integer
    invalidates every chain in the store at once."""
    with connect(migrated_db) as conn:
        _seed(conn)
        # Whatever the write path already attested is what must keep
        # verifying; attesting again here would hit the one-row-per-edge
        # index rather than test anything.
        attested = conn.execute(
            "SELECT count(*) FROM public.fact_attestation WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]
        assert attested > 0, "nothing was attested, so this test would prove nothing"

    _alembic_to(migrated_db, "0042")
    _alembic_to(migrated_db, "head")

    with connect(migrated_db) as conn:
        report = attestation.report(conn, GROUP)

    assert not report.altered, f"digests stopped verifying: {report.altered}"
    assert not report.vanished, f"facts went missing: {report.vanished}"
    assert report.n_attested > 0, "nothing was verified"
