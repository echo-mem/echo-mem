"""The window between a build and the next one.

A segment is a snapshot and Postgres keeps moving. These tests are about the
gap, and the first one is the reason this module exists at all.

Supersession does not add a row, it sets `t_invalid` on a row that is already
in the segment, recorded as live. A delta keyed on "what is new" never looks
at that row, so the retracted fact keeps coming back - and every test about
*writing* a supersession keeps passing, because the write is fine. For a
project whose distinguishing feature is bitemporal supersession, a stale index
that silently turns it off is the worst defect available.
"""

from __future__ import annotations

import time

import numpy as np
from hash_embedder import HashEmbedder

from echo_index.search import ScopeIndex
from echo_memory.index.build import build_scope
from echo_memory.index.reader import delta_size, scoped_search
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval.query_memory import vector_candidate_sql

GROUP = "delta-scope"


def _claim(conn, embedder, i: int, text: str, *, assume_new: bool) -> None:
    src, tgt = f"d-{i}-a", f"d-{i}-b"
    write_episode(
        conn, GROUP, f"sess-{i}-{'new' if assume_new else 'rev'}",
        [{"name": src, "type": "thing"}, {"name": tgt, "type": "thing"}],
        [{"source": src, "target": tgt, "relation_type": "relates_to",
          "confidence": "extracted", "fact": text}],
        {}, embedder, assume_new=assume_new,
    )


def _live_ids(conn) -> set[int]:
    return {
        int(r[0]) for r in conn.execute(
            """SELECT fe.edge_id::text::bigint
                 FROM public.fact_embedding fe
                 JOIN echo_memory."FACT" f ON f.id = fe.edge_id::text::graphid
                WHERE fe.group_id = %s
                  AND (f.properties ->> '"t_invalid"'::agtype) IS NULL""",
            (GROUP,),
        ).fetchall()
    }


def _sql_arm(conn, q: np.ndarray, limit: int) -> list[int]:
    conn.execute("SET hnsw.ef_search = 200")
    conn.execute("SET hnsw.iterative_scan = relaxed_order")
    rows = conn.execute(
        vector_candidate_sql(), [q.tolist(), GROUP, q.tolist(), limit],
    ).fetchall()
    return [
        int(r[0]) for r in sorted(rows, key=lambda r: (-float(r[1]), r[0]))
    ]


def test_a_fact_superseded_after_the_build_stops_being_returned(
    migrated_db, tmp_path,
):
    """The trap, pinned.

    The segment records this fact as live because it was live when the segment
    was built. Nothing about it is new, so a delta that only looks for new
    facts never sees it. Only a suppression pass keyed on `t_invalid` does.
    """
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(12):
            _claim(conn, embedder, i, f"the original claim {i}", assume_new=True)

        build_scope(conn, tmp_path, GROUP)
        before = _live_ids(conn)
        assert len(before) == 12

        # Retract one, by restating it. This sets t_invalid on a row the
        # segment already holds.
        _claim(conn, embedder, 0, "the revised claim 0", assume_new=False)
        after = _live_ids(conn)
        retired = before - after
        assert len(retired) == 1, "the fixture did not actually supersede anything"
        dead = retired.pop()

        now = int(time.time()) + 1
        seen: set[int] = set()
        for i in range(25):
            q = np.asarray(embedder.embed(f"probe {i}"), dtype=np.float32)
            hits = scoped_search(conn, tmp_path, GROUP, q, 50, now=now)
            assert hits is not None
            seen |= {h.edge_id for h in hits}

        assert dead not in seen, (
            "a superseded fact came back from the index: the suppression half "
            "of the delta is not running"
        )
        # And the fact that replaced it is there, which is the addition half.
        assert (after - before) <= seen


def test_a_fact_added_after_the_build_is_returned(migrated_db, tmp_path):
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(10):
            _claim(conn, embedder, i, f"claim {i}", assume_new=True)
        build_scope(conn, tmp_path, GROUP)

        _claim(conn, embedder, 99, "a brand new claim 99", assume_new=True)
        fresh = _live_ids(conn)
        with ScopeIndex.open(tmp_path, GROUP) as idx:
            assert idx.n == 10

        now = int(time.time()) + 1
        seen: set[int] = set()
        for i in range(25):
            q = np.asarray(embedder.embed(f"probe {i}"), dtype=np.float32)
            hits = scoped_search(conn, tmp_path, GROUP, q, 50, now=now)
            assert hits is not None
            seen |= {h.edge_id for h in hits}
        assert seen == fresh


def test_the_union_agrees_with_the_sql_path_after_both_kinds_of_change(
    migrated_db, tmp_path,
):
    """Additions and suppressions together, ranked against each other rather
    than appended. This is the check that the merged list is a ranking and not
    two lists glued end to end."""
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(20):
            _claim(conn, embedder, i, f"original {i}", assume_new=True)
        build_scope(conn, tmp_path, GROUP)

        for i in range(5):
            _claim(conn, embedder, i, f"revised {i}", assume_new=False)
        for i in range(50, 55):
            _claim(conn, embedder, i, f"added later {i}", assume_new=True)

        now = int(time.time()) + 1
        for i in range(25):
            q = np.asarray(embedder.embed(f"probe {i}"), dtype=np.float32)
            got = [h.edge_id for h in scoped_search(
                conn, tmp_path, GROUP, q, 10, now=now,
            )]
            assert got == _sql_arm(conn, q, 10)


def test_an_as_of_read_before_the_watermark_needs_no_delta(migrated_db, tmp_path):
    """Not an optimisation, a proof. A fact superseded at T only differs from
    the segment for queries at or after T, and T is later than the watermark
    by construction - so a read into the past is exact from the segment
    alone, no matter how much has happened since."""
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(10):
            _claim(conn, embedder, i, f"original {i}", assume_new=True)
        time.sleep(1.1)
        manifest = build_scope(conn, tmp_path, GROUP, watermark=int(time.time()))
        past = manifest.watermark

        for i in range(5):
            _claim(conn, embedder, i, f"revised {i}", assume_new=False)

        now = int(time.time()) + 1
        for i in range(10):
            q = np.asarray(embedder.embed(f"probe {i}"), dtype=np.float32)
            as_of_hits = scoped_search(
                conn, tmp_path, GROUP, q, 20, now=now, as_of=past,
            )
            with ScopeIndex.open(tmp_path, GROUP) as idx:
                direct = idx.search(q, 20, as_of=past)
            assert [h.edge_id for h in as_of_hits] == [h.edge_id for h in direct]


def test_an_unbuilt_scope_returns_none_so_the_caller_falls_back(
    migrated_db, tmp_path,
):
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        _claim(conn, embedder, 1, "a claim", assume_new=True)
        q = np.asarray(embedder.embed("probe"), dtype=np.float32)
        assert scoped_search(
            conn, tmp_path, GROUP, q, 10, now=int(time.time()),
        ) is None


def test_delta_size_reports_both_halves(migrated_db, tmp_path):
    """The number worth alerting on. A growing delta never breaks a read, it
    just stops the design being a single BLAS call, which is exactly the kind
    of degradation nobody attributes."""
    with connect(migrated_db) as conn:
        embedder = HashEmbedder()
        for i in range(10):
            _claim(conn, embedder, i, f"original {i}", assume_new=True)
        build_scope(conn, tmp_path, GROUP)
        assert delta_size(conn, tmp_path, GROUP, now=int(time.time()) + 1) == (0, 0)

        for i in range(3):
            _claim(conn, embedder, i, f"revised {i}", assume_new=False)
        for i in range(70, 72):
            _claim(conn, embedder, i, f"new {i}", assume_new=True)

        adds, sups = delta_size(conn, tmp_path, GROUP, now=int(time.time()) + 1)
        # Three revisions each retire an old row and write a new one, plus two
        # genuinely new facts: five rows the segment does not hold, three it
        # holds and must stop returning.
        assert sups == 3
        assert adds == 5
