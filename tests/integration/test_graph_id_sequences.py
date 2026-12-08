"""The sequences that replace AGE's id minting must not repeat an id.

An id is not a local matter. `fact_embedding.edge_id`,
`fact_attestation.edge_id`, `audit_entry.affected_edge_ids`,
`node_embedding.node_id` and seven more columns point at these numbers, and
`audit_entry` is append-only - a row referencing an id survives the fact it
referenced. Handing the same id out twice does not raise; it silently
attaches one fact's embedding, digest and history to another.

So the three ways a seed could be too low are each tested, not argued:

1. The relational table has rows. Covered by the max over that table.
2. AGE has rows the mirror never saw. Covered by the max over the label
   table.
3. AGE's counter is AHEAD of both, because a transaction took an id and
   rolled back. This is the one a naive `max(id)` seed misses entirely, and
   the id it would reuse may already be named in `audit_entry`.

The seed SQL is imported from the migration rather than copied, because a
copy would drift and this file would then be testing itself.
"""

from __future__ import annotations

import importlib

from hash_embedder import HashEmbedder

from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "id-sequences"

_m = importlib.import_module("echo_memory.migrations.versions.0045_graph_id_sequences")

NODE_SEQ = "public.graph_node_id_seq"
EDGE_SEQ = "public.graph_edge_id_seq"


def _reseed(conn) -> None:
    """Run the migration's own seeding statements again."""
    for label, table, column in _m._LABELS:
        conn.execute(_m._seed(label, table, column))


def _peek(conn, seq: str) -> int:
    """The next value the sequence would hand out, without consuming it."""
    return conn.execute(
        "SELECT last_value + 1 FROM pg_sequences"
        " WHERE schemaname = 'public' AND sequencename = %s",
        (seq.split(".")[1],),
    ).fetchone()[0]


def _write(conn, text: str, src: str, tgt: str) -> str:
    e = HashEmbedder()
    out = write_episode(
        conn, GROUP, "s1",
        [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
        [{"source": src, "target": tgt, "relation_type": "relates_to",
          "fact": text, "confidence": "extracted"}],
        {}, e, assume_new=True,
    )
    assert out.get("edges_created"), out
    return out["edges_created"][0]


def test_an_empty_store_continues_ages_numbering(migrated_db):
    """The first id the sequence mints is the first id AGE would have. A
    store that has written nothing and a store migrated before writing must
    not diverge."""
    with connect(migrated_db) as conn:
        node_label, edge_label = (
            conn.execute(
                "SELECT id FROM ag_catalog.ag_label WHERE name = %s", (name,)
            ).fetchone()[0]
            for name in ("Node", "FACT")
        )
        assert _peek(conn, NODE_SEQ) == (node_label << 48) | 1
        assert _peek(conn, EDGE_SEQ) == (edge_label << 48) | 1


def test_the_seed_clears_every_id_already_in_the_store(migrated_db):
    with connect(migrated_db) as conn:
        for i in range(5):
            _write(conn, f"fact {i}", f"source {i}", f"target {i}")
        highest_edge = conn.execute(
            "SELECT max(edge_id) FROM public.graph_edge"
        ).fetchone()[0]
        highest_node = conn.execute(
            "SELECT max(node_id) FROM public.graph_node"
        ).fetchone()[0]
        assert highest_edge and highest_node, "the fixture wrote nothing"

        _reseed(conn)

        assert _peek(conn, EDGE_SEQ) > highest_edge
        assert _peek(conn, NODE_SEQ) > highest_node


def test_the_seed_clears_an_id_age_minted_but_never_committed(migrated_db):
    """The case a max(id) seed cannot see.

    This models a store being MIGRATED, not a store being written. New ids
    come from `public.graph_edge_id_seq` now, so AGE's counter can no longer
    run ahead of anything here - but every store that upgrades carries one
    that already did. AGE's counter is not transactional: a write that took
    an id and rolled back left the counter advanced with no row behind it,
    and `audit_entry` is append-only, so a row may still name that id.
    Handing it out again attaches one fact's embedding, digest and history
    to another.

    So the fixture puts AGE's counter where an upgrading store would have
    it: past every row, with no row at that value.
    """
    with connect(migrated_db) as conn:
        _write(conn, "a committed fact", "alpha", "beta")
        label = conn.execute(
            "SELECT id FROM ag_catalog.ag_label WHERE name = 'FACT'"
        ).fetchone()[0]
        highest = conn.execute(
            "SELECT max(edge_id) FROM public.graph_edge"
        ).fetchone()[0]

        # Four past the highest row, which is the shape of a rolled-back
        # write: the counter moved, nothing was stored.
        ahead = (highest & ((1 << 48) - 1)) + 4
        conn.execute(
            f"""SELECT setval('{GRAPH}."FACT_id_seq"', %s, true)""", (ahead,)
        )
        packed = (label << 48) | ahead
        rows = conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE edge_id = %s", (packed,)
        ).fetchone()[0]
        assert rows == 0, "the fixture's burnt id belongs to a real row"
        assert packed > highest, "the fixture did not put the counter ahead"

        _reseed(conn)

        assert _peek(conn, EDGE_SEQ) > packed, (
            f"the sequence would hand out {packed}, which AGE already minted"
        )


def test_node_ids_and_edge_ids_never_meet(migrated_db):
    """Disjoint ranges are what make audit_entry.affected_node_id and
    affected_edge_ids impossible to confuse, and they are a property of the
    encoding rather than of how many rows there are."""
    with connect(migrated_db) as conn:
        for i in range(3):
            _write(conn, f"fact {i}", f"source {i}", f"target {i}")
        nodes = {
            r[0] for r in conn.execute(
                "SELECT node_id FROM public.graph_node"
            ).fetchall()
        }
        edges = {
            r[0] for r in conn.execute(
                "SELECT edge_id FROM public.graph_edge"
            ).fetchall()
        }
    assert nodes and edges
    assert not (nodes & edges)
    assert max(nodes) < min(edges), "the two ranges have started to approach"


def test_reseeding_is_idempotent(migrated_db):
    """The migration runs again on a store it has already seeded - on this
    project's cloud it runs on every deploy. A second pass must not move the
    sequence backwards, and must not skip a block of ids either."""
    with connect(migrated_db) as conn:
        _write(conn, "a fact", "alpha", "beta")
        _reseed(conn)
        first = _peek(conn, EDGE_SEQ)
        _reseed(conn)
        assert _peek(conn, EDGE_SEQ) == first
