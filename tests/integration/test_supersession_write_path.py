"""Superseding a fact must survive the write path's own mirror reconcile.

`graph_edge_active_uniq` is `UNIQUE (group_id, start_id, end_id,
relation_type) WHERE t_invalid IS NULL`. A supersession is by definition a
second fact with that exact tuple: `_find_active_edge` looks the old one up by
it. write_episode creates the replacement BEFORE retiring the original, so any
reconcile that lands the replacement while the original is still live in the
mirror hits that index.

AGE has no such index, so this failure does not exist on that side and nothing
before the mirror could have found it.
"""

from __future__ import annotations

from fake_embedder import REFERENCE, VectorEmbedder

from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode

GROUP = "g-supersede-write"


def _write(conn, fact_text: str) -> dict:
    e = VectorEmbedder({fact_text: REFERENCE, "billing": REFERENCE, "Razorpay": REFERENCE})
    return write_episode(
        conn, GROUP, "s1",
        [{"name": "billing", "type": "x"}, {"name": "Razorpay", "type": "x"}],
        [{"source": "billing", "target": "Razorpay", "relation_type": "uses",
          "fact": fact_text, "confidence": "extracted"}],
        {"billing": {"resolved_to": "new"}, "Razorpay": {"resolved_to": "new"}},
        e, assume_new=True,
    )


def test_a_supersession_does_not_collide_in_the_mirror(migrated_db):
    with connect(migrated_db) as conn:
        first = _write(conn, "billing uses Razorpay for cards")
        assert first.get("edges_created"), first
        second = _write(conn, "billing uses Razorpay for UPI as well")
        assert second.get("edges_created"), second
        assert second.get("superseded"), (
            "the fixture did not supersede, so it is not testing the collision"
        )

        live = conn.execute(
            """SELECT count(*) FROM public.graph_edge
                WHERE group_id = %s AND t_invalid IS NULL""",
            (GROUP,),
        ).fetchone()[0]
        total = conn.execute(
            "SELECT count(*) FROM public.graph_edge WHERE group_id = %s", (GROUP,)
        ).fetchone()[0]

    assert (live, total) == (1, 2), f"{live} live of {total} mirrored"
