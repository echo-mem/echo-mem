"""Does the vector index return what an exact scan would.

Every retrieval in this system is filtered: `WHERE group_id = %s` before
`ORDER BY embedding <#> %s`. That shape is the one HNSW is worst at. An index
scan under a selective filter can stop at the first candidate batch and return
fewer rows than the LIMIT asked for, and it does it *silently* - no error, no
warning, just a shorter answer. This project has already met that once:
`infra/db.py` records 25 of 50 rows coming back on a real scope, which is why
`hnsw.iterative_scan = strict_order` is set on every connection.

So the mitigation exists. What did not exist until this module is anything
that checks the mitigation is still working, on the scopes a customer actually
has. A setting that is correct in `db.py` and wrong in effect is exactly the
shape of defect this codebase keeps finding: the BM25 statistics were absent
while the setting said BM25 was on, and `unattributed_facts` reported a clean
store while thirty facts had no author. A control that asserts its own
configuration cannot see the failure it was written for.

This measures the outcome instead. It runs the SHIPPED query twice - once as
the planner would, once with index scans disabled so the answer is exact by
construction - and compares the two sets of ids. The difference is what
retrieval is losing.

**It executes `vector_candidate_sql()` rather than a copy of it.** That
function's own docstring records the trap: a template filled in by two callers
who each have to remember the full placeholder set has already sprung twice.
A recall check written against its own private copy of the query would measure
a query nobody runs.

**Vacuity is reported, not hidden.** If the planner does not use the index -
small scope, missing index, pgvector too old - then approximate and exact are
the same scan and recall is 1.0 for a reason that says nothing about HNSW.
That is a real and good answer, but it is not a passing grade, and a check
that printed "recall 1.000" either way would be the vacuous test this project
has written down twice. `index_used` carries it.

**The probes are stored vectors, which biases the number upward.** A probe
drawn from the scope is guaranteed to find at least itself, so recall is
flattered by roughly 1/k. The alternative - random vectors - probes regions of
the space where the scope has no data at all and measures nothing useful. The
bias is small, stated, and in the safe direction: a scope that looks lossy
here is certainly lossy.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass

from echo_memory.infra.logging import get_logger
from echo_memory.retrieval.fusion import LIST_DEPTH
from echo_memory.retrieval.query_memory import vector_candidate_sql

_logger = get_logger("index_recall")

# How many probe queries. Twenty is what the ef_search table in infra/db.py
# was measured with, and the point here is to match that method rather than
# invent a second one.
DEFAULT_PROBES = 20

# Below this, the report says the measurement is thin rather than letting a
# three-probe mean read like a result.
MIN_MEANINGFUL_PROBES = 5


@dataclass(frozen=True)
class RecallReport:
    """What the index returned against what was there to return."""

    group_id: str
    facts: int
    probes: int
    k: int
    mean_recall: float
    worst_recall: float
    #: Probes where the index missed at least one row the exact scan found.
    lossy: int
    #: Probes where the index returned FEWER rows than the exact scan. This is
    #: the specific failure strict_order exists to prevent, so it is counted
    #: separately from ordinary recall loss.
    short: int
    #: Whether the planner actually used a vector index. False means this
    #: measurement says nothing about HNSW - see the module docstring.
    index_used: bool
    #: The scan node the planner chose, for a reader who wants to know why.
    plan_node: str

    @property
    def meaningful(self) -> bool:
        return self.index_used and self.probes >= MIN_MEANINGFUL_PROBES

    @property
    def lossless(self) -> bool:
        return self.lossy == 0 and self.short == 0


def _probe_vectors(conn, group_id: str, n: int) -> list[list[float]]:
    """A stable sample of this scope's own embeddings.

    Ordered by a hash rather than `random()`, for the reason recorded in
    query_memory's adaptive floor: a sample that reshuffles per call makes the
    measurement unable to reproduce itself, and three of ten evaluation
    questions once returned different results across identical runs because of
    exactly that.

    The hash is of the **embedding**, not of `edge_id`. Ordering by the id was
    stable across repeated calls on one store, which is what this docstring
    claimed and all it ever delivered, but `edge_id` is a sequence value: the
    same facts written into a different store, or re-ingested after an
    erasure, get different ids and therefore a different sample. Measured on
    two scopes holding byte-identical facts, the id ordering drew probes
    {6, 2, 9} from one and {0, 10, 11} from the other, while the embedding
    ordering drew {0, 4, 11} from both.

    That is a defect in the diagnostic and not only in the tests that read it.
    `measure` exists to answer "is this index losing rows", and an answer that
    moves when the data has not is not an answer. It also made
    `test_detects_loss_and_pins_what_each_scan_mode_recovers` nondeterministic
    in CI, where it failed one contributor's pull request and passed the same
    merge commit on a re-run.

    The embedding is in this table, so this costs no join, and identical text
    through one model gives an identical vector. A model change redraws the
    sample, which is correct: those are different vectors, so it is different
    data and a recall number from before the change does not describe it.
    """
    rows = conn.execute(
        """SELECT embedding FROM public.fact_embedding
            WHERE group_id = %s ORDER BY md5(embedding::text) LIMIT %s""",
        (group_id, n),
    ).fetchall()
    return [r[0] for r in rows]


def _fact_count(conn, group_id: str) -> int:
    row = conn.execute(
        "SELECT count(*) FROM public.fact_embedding WHERE group_id = %s",
        (group_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def _plan_node(conn, sql: str, params: list) -> tuple[bool, str]:
    """Whether a vector index is in the plan, and what the scan node is.

    Matched on the literal string 'hnsw' appearing in the plan text. Coarse on
    purpose: the alternative is parsing the JSON plan tree and matching index
    names, which breaks the first time somebody builds an ivfflat index or
    renames one, and this only has to answer a yes/no question honestly.
    """
    rows = conn.execute("EXPLAIN " + sql, params).fetchall()
    text = "\n".join(str(r[0]) for r in rows)
    used = "hnsw" in text.lower() or "ivfflat" in text.lower()
    node = next(
        (ln.strip().lstrip("->").strip() for ln in text.splitlines()
         if "Scan" in ln),
        "unknown",
    )
    return used, node.split("  ")[0]


def _ids(rows) -> list[str]:
    return [str(r[0]) for r in rows]


def measure(
    conn, group_id: str, k: int = LIST_DEPTH, probes: int = DEFAULT_PROBES,
) -> RecallReport:
    """Run the shipped vector query with and without the index, and diff.

    `k` defaults to LIST_DEPTH because that is the depth retrieval actually
    asks for. Measuring recall at a depth nothing requests would be measuring
    a query nobody runs, which is the same mistake as copying the SQL.
    """
    facts = _fact_count(conn, group_id)
    sql = vector_candidate_sql(as_of=None, only=False)

    vectors = _probe_vectors(conn, group_id, probes)
    if not vectors:
        return RecallReport(
            group_id=group_id, facts=facts, probes=0, k=k, mean_recall=1.0,
            worst_recall=1.0, lossy=0, short=0, index_used=False,
            plan_node="no embeddings",
        )

    index_used, plan_node = _plan_node(
        conn, sql, [vectors[0], group_id, vectors[0], k]
    )

    recalls: list[float] = []
    lossy = short = 0
    for vec in vectors:
        params: list = [vec, group_id, vec, k]
        approx = set(_ids(conn.execute(sql, params).fetchall()))

        # SET LOCAL inside an explicit transaction, because the pool runs with
        # autocommit on - see infra/db.py, where the same fact is why
        # ef_search is set per connection rather than per statement.
        with conn.transaction():
            conn.execute("SET LOCAL enable_indexscan = off")
            conn.execute("SET LOCAL enable_bitmapscan = off")
            # And seqscan back ON, which is not redundant. enable_* are cost
            # penalties rather than prohibitions, so if the caller's session
            # has disabled sequential scans the planner answers the "exact"
            # arm with the very index this is trying to measure against, both
            # arms agree by construction, and the check reports a perfect
            # score having compared the index to itself. Found exactly that
            # way: a test that forced an index plan silently made every probe
            # vacuous.
            conn.execute("SET LOCAL enable_seqscan = on")
            conn.execute("SET LOCAL enable_sort = on")
            exact = set(_ids(conn.execute(sql, params).fetchall()))

        if not exact:
            continue
        hit = len(approx & exact) / len(exact)
        recalls.append(hit)
        if hit < 1.0:
            lossy += 1
        if len(approx) < len(exact):
            short += 1

    if not recalls:
        recalls = [1.0]

    report = RecallReport(
        group_id=group_id, facts=facts, probes=len(recalls), k=k,
        mean_recall=statistics.fmean(recalls), worst_recall=min(recalls),
        lossy=lossy, short=short, index_used=index_used, plan_node=plan_node,
    )
    # extra={"fields": ...}, not bare kwargs: this is a stdlib Logger, and the
    # module docstring in infra/logging.py records that call sites reaching for
    # the kwarg idiom were silently dropping every field they passed.
    _logger.info(
        "index recall measured",
        extra={"fields": {
            "group_id": group_id,
            "facts": facts,
            "mean_recall": round(report.mean_recall, 4),
            "worst_recall": round(report.worst_recall, 4),
            "lossy": lossy,
            "short": short,
            "index_used": index_used,
        }},
    )
    return report


def render(report: RecallReport) -> str:
    """What the index returned, and what the number is worth."""
    r = report
    lines = [
        f"{r.group_id}",
        f"  {r.facts} fact(s), {r.probes} probe(s) at depth {r.k}",
        "",
    ]

    if r.probes == 0:
        lines.append("  No embeddings in this scope, so there is nothing to verify.")
        return "\n".join(lines) + "\n"

    if not r.index_used:
        lines += [
            f"  The planner chose {r.plan_node!r}, not a vector index.",
            "",
            "  Every row was compared, so retrieval here is exact and loses",
            "  nothing. That is a true answer and NOT a verdict on HNSW: this",
            "  scope is small enough, or has no vector index, so the question",
            "  this command exists to ask was never put to one.",
        ]
        return "\n".join(lines) + "\n"

    lines += [
        f"  mean recall   {r.mean_recall:.4f}",
        f"  worst recall  {r.worst_recall:.4f}",
        f"  lossy probes  {r.lossy} of {r.probes}",
        f"  short probes  {r.short} of {r.probes}",
        "",
    ]

    if r.lossless:
        lines += [
            "  The index returned exactly what a full scan returns, on every",
            "  probe. Retrieval is losing nothing in this scope.",
        ]
    else:
        lines += [
            "  The index is returning less than the data holds.",
            "",
            "  Facts that are present, attested and correct are not reaching",
            "  the caller, and nothing in a normal query reports that: a short",
            "  answer and a complete one look identical from outside.",
        ]
        if r.short:
            lines += [
                "",
                f"  {r.short} probe(s) came back SHORT - fewer rows than the",
                "  scan found. That is the failure hnsw.iterative_scan is set",
                "  to prevent; check that the database is pgvector 0.8 or newer",
                "  and that the setting survived (see infra/db.py).",
            ]
        lines += [
            "",
            "  Raising ECHO_MEMORY_HNSW_EF_SEARCH widens the search and costs",
            "  latency. Published measurements say it stops helping on very",
            "  selective filters, so verify the change here rather than",
            "  assuming it worked.",
        ]

    if not r.meaningful and r.index_used:
        lines += [
            "",
            f"  Thin: {r.probes} probe(s). Treat this as a smoke test rather",
            f"  than a measurement below {MIN_MEANINGFUL_PROBES}.",
        ]

    return "\n".join(lines) + "\n"
