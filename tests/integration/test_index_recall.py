"""The recall check has to be able to fail.

A verifier that cannot distinguish a healthy index from a lossy one is worse
than no verifier: it prints a number that reads as assurance. This project has
written that lesson down twice - four licence guards passed while the README
sold the wrong terms for eight days, and two of four tests passed with the
feature removed because the table was never truncated.

So the pair that matters here is `test_detects_loss` and `test_strict_order_is_
lossless`. The first turns OFF the mitigation `infra/db.py` installs and
asserts the check notices; the second leaves the shipped setting in place and
asserts it does not. If someone breaks `hnsw.iterative_scan`, the second fails.
If someone breaks the checker, the first fails. Neither can pass vacuously.

`enable_seqscan = off` is used to force an index-ordered plan, for the reason
test_vector_index.py gives for the same trick: on a table this size a scan
really is cheaper and the planner is right to choose it. What is being asked
is what happens WHEN the index is used, which on a customer's 100k-fact scope
is every query.
"""

from __future__ import annotations

from hash_embedder import HashEmbedder

from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval import index_recall

GROUP = "recall-check"

# Many scopes, few facts each. THIS IS THE POINT, not incidental setup.
#
# A first version of this file seeded 120 facts into one scope and could not
# make the index lose anything: with a single tenant in the database the
# `WHERE group_id = %s` filter matches everything, so there is no filtering
# for HNSW to get wrong, and recall was 1.0 even at ef_search=1 with
# iterative_scan off. The bug being guarded against only exists when the
# scope being searched is a small fraction of the index - which is every
# multi-tenant deployment and none of a single-tenant test.
SCOPES = 12
PER_SCOPE = 10


def _seed(conn) -> HashEmbedder:
    embedder = HashEmbedder()
    for s in range(SCOPES):
        group = GROUP if s == 0 else f"{GROUP}-noise-{s}"
        for i in range(PER_SCOPE):
            n = s * PER_SCOPE + i
            write_episode(
                conn, group, f"s{n}",
                [{"name": f"service {n}", "type": "component"},
                 {"name": f"incident {n}", "type": "event"}],
                [{"source": f"service {n}", "target": f"incident {n}",
                  "relation_type": "caused", "confidence": "extracted",
                  "fact": f"service {n} went down during incident {n}"}],
                {}, embedder, assume_new=True,
            )
    return embedder


def test_reports_vacuity_rather_than_a_passing_number(migrated_db):
    """With no index in the plan, the answer is exact and says so.

    The failure this guards against is the check printing "recall 1.0000" on
    a scope where no index was consulted, which is true and worthless and
    would be read as a clean bill of health.
    """
    conn = connect(migrated_db)
    _seed(conn)

    report = index_recall.measure(conn, GROUP, probes=5)

    assert report.index_used is False, report.plan_node
    assert report.lossless, "an exact scan cannot lose rows"
    assert report.meaningful is False, (
        "a measurement that never reached the index must not read as meaningful"
    )
    rendered = index_recall.render(report)
    assert "not a vector index" in rendered
    assert "NOT a verdict on HNSW" in rendered


def _bulk_noise(conn, rows: int = 20_000) -> None:
    """Fill the index with other tenants, cheaply.

    Inserted straight into fact_embedding rather than through write_episode,
    which would take minutes. These rows deliberately have no matching FACT
    edge: the shipped query inner-joins to it, so they can never appear in a
    result. What they do is make the target scope a tiny fraction of the HNSW
    graph, which is the only condition under which the index loses anything.
    """
    conn.execute(
        """INSERT INTO public.fact_embedding (edge_id, group_id, embedding)
           SELECT (1000000 + i)::bigint, 'bulk-noise',
                  (SELECT array_agg(random())::vector(384)
                     FROM generate_series(1, 384) d
                    WHERE d IS NOT NULL OR i IS NOT NULL)
             FROM generate_series(1, %s) i""",
        (rows,),
    )


def test_detects_loss_and_pins_what_each_scan_mode_recovers(migrated_db):
    """The pair that makes this module worth having, measured on one index.

    20,010 vectors, 10 of them in the scope being searched - 0.05%
    selectivity, which is an ordinary multi-tenant shape and the regime
    published benchmarks say HNSW degrades in.

    Measured 2026-12-02 at k=10 by this test:

        iterative_scan   ef_search   mean recall
        off                     40         0.000
        strict_order            40         0.300
        strict_order           200         0.633
        relaxed_order           40         1.000

    Three things are pinned.

    The checker can see loss. With iterative_scan off the index returns
    NOTHING, no error, and this reports it. A checker that cannot fail is
    worse than none, because its number reads as assurance.

    strict_order is NOT a fix at this selectivity. It was shipped as one. It
    recovers 0.300 of what a full scan finds, and raising ef_search to 200
    only reaches 0.633.

    relaxed_order IS. It is now what infra/db.py sets, because the ordering
    it relaxes is re-done in Python by `_vector_candidates` and was therefore
    being paid for and discarded.

    Seeding costs ~25s; all three modes are measured against one index.
    """
    conn = connect(migrated_db)
    _seed(conn)
    _bulk_noise(conn)
    # Forced, and safe to force: at 0.05% selectivity the planner prefers the
    # group_id btree, which is the right call and not the plan under test.
    # measure()'s exact arm re-enables seqscan and sort locally, so this
    # biases only the approximate side - the side being measured.
    for off in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
        conn.execute(f"SET {off} = off")
    conn.execute("SET hnsw.ef_search = 40")

    def at(mode: str):
        conn.execute(f"SET hnsw.iterative_scan = {mode}")
        return index_recall.measure(conn, GROUP, k=10, probes=3)

    without, strict, relaxed = at("off"), at("strict_order"), at("relaxed_order")

    assert without.index_used and strict.index_used and relaxed.index_used

    # 1. The checker can see loss.
    assert not without.lossless, (
        "with iterative_scan off the index returned everything a full scan "
        "did, so this checker cannot see loss at all"
    )
    # Inclusive, with a tolerance, and that is not slack. 0.2 is a designed
    # ceiling: the fixture is built so this mode recovers at most one of five.
    # Three probes each recovering exactly 0.2 average to 0.20000000000000004
    # in IEEE754, so a strict `< 0.2` fails on the float representation while
    # the property it checks holds. That is what failed contributor PR #237 in
    # CI, printing `assert 0.20000000000000004 < 0.2`, and it would keep
    # failing now that the probe sample is deterministic rather than failing
    # only sometimes.
    assert without.mean_recall <= 0.2 + 1e-9, without
    assert without.short > 0, without
    assert "returning less than the data holds" in index_recall.render(without)

    # 2. strict_order helps and is not enough.
    assert strict.mean_recall > without.mean_recall, strict
    assert not strict.lossless, (
        f"strict_order is now lossless at this selectivity (was 0.300 on "
        f"2026-12-02, got {strict.mean_recall:.3f}). If pgvector improved, "
        f"re-measure and invert this deliberately rather than deleting it."
    )

    # 3. relaxed_order is the shipped setting because it loses nothing.
    assert relaxed.lossless, (
        f"relaxed_order lost rows: mean {relaxed.mean_recall:.3f}, "
        f"{relaxed.lossy} lossy, {relaxed.short} short. infra/db.py selects "
        f"it on the strength of this being 1.000; if that no longer holds the "
        f"setting needs revisiting, not this assertion."
    )


def test_an_empty_scope_is_not_an_error(migrated_db):
    conn = connect(migrated_db)
    report = index_recall.measure(conn, "nothing-here", probes=5)

    assert report.probes == 0
    assert report.facts == 0
    assert "nothing to verify" in index_recall.render(report)


def test_the_probe_sample_is_the_same_in_two_stores_holding_the_same_facts(
    migrated_db,
):
    """The sample must follow the data, not the row ids.

    `_probe_vectors` ordered by `md5(edge_id::text)` and its docstring called
    that stable. It was stable across repeated calls on one store and nothing
    more: `edge_id` is a sequence, so the same facts written a second time
    draw a different sample and `measure` reports a different recall for data
    that did not change. A diagnostic whose answer moves on its own cannot be
    used to decide anything.

    This is written as two scopes rather than two databases because that is
    the same defect in the cheap form: the second scope's rows are allocated
    ids after the first's, exactly as a re-ingest or a second store would be.
    Under the old ordering the two samples shared nothing.
    """
    conn = connect(migrated_db)
    embedder = HashEmbedder()
    facts = [
        f"service {i} went down during incident {i}" for i in range(12)
    ]

    def write(group: str) -> None:
        for i, fact in enumerate(facts):
            write_episode(
                conn, group, f"{group}-s{i}",
                [{"name": f"service {i}", "type": "component"},
                 {"name": f"incident {i}", "type": "event"}],
                [{"source": f"service {i}", "target": f"incident {i}",
                  "relation_type": "caused", "confidence": "extracted",
                  "fact": fact}],
                {}, embedder, assume_new=True,
            )

    write("probe-stability-first")
    write("probe-stability-second")

    first = index_recall._probe_vectors(conn, "probe-stability-first", 3)
    second = index_recall._probe_vectors(conn, "probe-stability-second", 3)

    assert len(first) == 3, first
    assert first == second, (
        "two scopes holding identical facts drew different probe samples, so "
        "the sample is keyed on row ids rather than on the data"
    )

    # And still stable call to call, which is the property the original
    # ordering did have and this must not lose.
    assert index_recall._probe_vectors(conn, "probe-stability-first", 3) == first
