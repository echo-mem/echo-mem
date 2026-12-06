"""Does Echo Index return what the engine it replaces returns, on YOUR store?

Every parity claim this project makes about Echo Index was measured on the
author's data: 75 of 75 queries identical across three scopes of 1,082, 512
and 499 facts. That is evidence, and it is not evidence about your store.

Retrieval is the one part of this system whose correctness depends on the
data. A filter's selectivity, a scope's size, how clustered the embeddings
are - all of it changes under somebody else's corpus, and the defect that
started this work was exactly a retriever that behaved differently at a
selectivity nobody had tested. So the check ships, rather than the number.

The shape of the check
----------------------
Queries are drawn from the store's own vectors, because a query embedded from
invented text is a query about a region of the space the store may not
occupy. Real stored vectors land where the data actually is, which is where
disagreements hide.

The reference arm is the shipped SQL path at `relaxed_order` with
`ef_search=200` - pgvector's most accurate configuration. Running it any
weaker would let Echo Index win by being compared against a retriever already
known to lose rows, and a parity check you can pass by lowering the other
side is not a check.

What a disagreement means
-------------------------
Not necessarily a bug in Echo Index. The reference arm is approximate: at low
selectivity it is the arm that drops rows, which is the whole reason this
layer exists. So the report names the ids each side returned and which side
had the higher cosine, and leaves the conclusion to a person. An exact scan
beating an approximate index on recall is the expected result, not a failure.

A disagreement where the SQL arm returns a fact scoring HIGHER than anything
Echo Index returned is the serious one. That direction cannot be explained by
approximation, and it means the segment is missing a row the store holds.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from echo_memory.index.reader import scoped_search
from echo_memory.index.vector import ScopeIndex
from echo_memory.retrieval.query_memory import vector_candidate_sql

DEFAULT_TRIALS = 50
DEFAULT_K = 10


@dataclass(slots=True)
class ScopeReport:
    group_id: str
    rows: int
    trials: int = 0
    agreed: int = 0
    index_ms: float = 0.0
    sql_ms: float = 0.0
    #: (trial, ids only SQL returned, ids only the index returned)
    disagreements: list[tuple[int, list[str], list[str]]] = field(default_factory=list)
    #: Disagreements where SQL found something scoring above the index's best.
    missing_rows: int = 0
    skipped: str | None = None

    @property
    def rate(self) -> float:
        return self.agreed / self.trials if self.trials else 0.0

    @property
    def speedup(self) -> float:
        return self.sql_ms / self.index_ms if self.index_ms else 0.0


def verify_scope(
    conn,
    root: Path,
    group_id: str,
    *,
    trials: int = DEFAULT_TRIALS,
    k: int = DEFAULT_K,
    seed: int = 0,
) -> ScopeReport:
    """Compare both retrievers over `trials` queries drawn from the scope."""
    idx = ScopeIndex.open(root, group_id)
    if idx is None:
        return ScopeReport(group_id, 0, skipped="no segment; run `index build`")
    try:
        rows = idx.n
        if rows == 0:
            return ScopeReport(group_id, 0, skipped="scope is empty")
        rng = np.random.default_rng(seed)
        picks = rng.choice(rows, size=min(trials, rows), replace=False)
        queries = [np.ascontiguousarray(idx.vectors[i], dtype=np.float32) for i in picks]
    finally:
        idx.close()

    report = ScopeReport(group_id, rows)
    sql = vector_candidate_sql(as_of=None, only=False)
    now = int(time.time())

    for trial, q in enumerate(queries):
        conn.execute("SET hnsw.ef_search = 200")
        conn.execute("SET hnsw.iterative_scan = relaxed_order")
        started = time.perf_counter()
        raw = conn.execute(sql, [q.tolist(), group_id, q.tolist(), k]).fetchall()
        report.sql_ms += (time.perf_counter() - started) * 1000
        ranked = sorted(raw, key=lambda r: (-float(r[1]), r[0]))
        sql_ids = [str(r[0]) for r in ranked]
        sql_best = {str(r[0]): float(r[1]) for r in ranked}

        started = time.perf_counter()
        hits = scoped_search(conn, root, group_id, q, k, now=now) or []
        report.index_ms += (time.perf_counter() - started) * 1000
        index_ids = [str(h.edge_id) for h in hits]

        report.trials += 1
        if index_ids == sql_ids:
            report.agreed += 1
            continue

        only_sql = [i for i in sql_ids if i not in set(index_ids)]
        only_index = [i for i in index_ids if i not in set(sql_ids)]
        report.disagreements.append((trial, only_sql, only_index))

        # The direction that cannot be approximation.
        #
        # Compared against the index's WEAKEST returned hit, not its best. The
        # first version used the best, and it never fired: queries are drawn
        # from the store's own vectors, so the index always returns the query
        # itself at ~1.0 and nothing can score above that. A detector that
        # cannot fire is the exact thing this command exists to replace, and
        # it took a test that halved a segment to notice.
        #
        # The index claims to return the top k by score. So if the SQL arm
        # found a fact scoring above the index's k-th best, and the index did
        # not return it, the index's top k is wrong - or it returned fewer
        # than k while the store held more, which is the same fault.
        if only_sql:
            if len(hits) < k:
                report.missing_rows += 1
            else:
                floor = min(h.score for h in hits)
                if any(sql_best[i] > floor + 1e-6 for i in only_sql):
                    report.missing_rows += 1

    return report


def render(reports: list[ScopeReport], root: Path) -> str:
    out = [f"index root: {root}", ""]
    worst = 1.0
    serious = 0
    for r in reports:
        if r.skipped:
            out.append(f"{r.group_id}: skipped, {r.skipped}")
            continue
        worst = min(worst, r.rate)
        serious += r.missing_rows
        out.append(
            f"{r.group_id}: {r.agreed}/{r.trials} identical "
            f"({r.rate:.1%}), {r.rows:,} rows, "
            f"sql {r.sql_ms / max(r.trials, 1):.2f}ms vs "
            f"index {r.index_ms / max(r.trials, 1):.3f}ms "
            f"({r.speedup:.0f}x)"
        )
        for trial, only_sql, only_index in r.disagreements[:3]:
            out.append(
                f"    query {trial}: sql only {only_sql or '-'}, "
                f"index only {only_index or '-'}"
            )
        if len(r.disagreements) > 3:
            out.append(f"    ... and {len(r.disagreements) - 3} more")
        if r.missing_rows:
            out.append(
                f"    {r.missing_rows} of them have the SQL arm returning a "
                "fact scoring ABOVE anything the index returned"
            )

    out.append("")
    if serious:
        out.append(
            f"PROBLEM: {serious} quer(ies) found a higher-scoring fact through "
            "SQL than the index returned at all. Approximation cannot explain "
            "that direction - the segment is missing rows the store holds. "
            "Rebuild the scope (`index build <scope>`); if it persists, the "
            "index is wrong and should stay off."
        )
    elif worst == 1.0:
        out.append(
            "Both retrievers agreed on every query. Note what that does and "
            "does not say: the SQL arm is approximate, so agreement means the "
            "two found the same answer here, not that either is exact."
        )
    else:
        out.append(
            "The two disagreed, and every disagreement was the index returning "
            "something the SQL arm scored lower or missed. That is the "
            "expected direction: an exact scan beating an approximate index on "
            "recall is why this layer exists, not a fault in it."
        )
    return "\n".join(out) + "\n"


__all__ = ["DEFAULT_K", "DEFAULT_TRIALS", "ScopeReport", "render", "verify_scope"]
