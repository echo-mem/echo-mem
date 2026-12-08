"""Reading a traversal through Echo Graph, or decling to.

The vector side reconciles: a segment answers, Postgres supplies what has
changed since, and the two are merged. A traversal cannot be reconciled that
way. An edge written after the watermark does not reorder a path, it *creates*
one, and no amount of patching a result set afterwards recovers a chain that
was never walked.

So this module has two answers and no third: the structure is exact for the
moment being asked about, or the caller uses SQL. That is why every function
here returns `None` rather than a partial answer, and why a `None` is not an
error - it is the normal response for a scope that has been written to since
its last build, which is most scopes most of the time until a rebuild lands.

The alternative was a fast path keyed on something cheaper than freshness,
and this project has spent the week learning what that costs: a check that is
usually right is a check that is wrong in exactly the cases nobody tests.
"""

from __future__ import annotations

from pathlib import Path

from echo_graph.csr import ScopeGraph
from echo_memory.graph import epoch as graph_epoch
from echo_memory.index import config
from echo_memory.infra.logging import get_logger

_logger = get_logger(__name__)


def _open(conn, root: Path | None, group_id: str, moment: int) -> ScopeGraph | None:
    """The scope's CSR if it is exact, else None.

    Three ways to get None, all ordinary: the index is switched off, this
    scope has never been built, or something has been written since the build.
    None of them is worth a log line at anything above debug - they are the
    steady state of a store nobody has run `index build` on.

    Freshness is the scope's epoch, not the moment. The epoch answers "has
    anything changed since this was built" exactly, and when the answer is no
    the structure is exact for ANY moment, including now. A watermark cannot
    say that: it is a moment, a reader asking about now is always after it,
    and this project measured the consequence - the CSR was consulted 94
    times across its own trace tests and served 0.

    `fresh_as_of` is still the answer for a segment built before the epoch
    existed, which carries no `source_version`. That is the old behaviour,
    kept for old segments only, and it is the conservative side of the
    trade: such a segment answers historical reads and refuses current ones,
    exactly as before, until something rebuilds it.
    """
    if not config.enabled():
        return None
    g = ScopeGraph.open(root or config.root(), group_id)
    if g is None:
        return None
    if g.manifest.source_version is None:
        fresh = g.fresh_as_of(moment)
    else:
        fresh = g.matches_source(graph_epoch.current_epoch(conn, group_id))
    if not fresh:
        g.close()
        return None
    return g


def causal_step(
    conn,
    root: Path | None,
    group_id: str,
    nodes: list[str],
    *,
    upstream: bool,
    moment: int,
    as_of: int | None = None,
) -> list[tuple[str, str, str, str]] | None:
    """`causality._causal_step`, from the CSR. None means use SQL.

    Ids go in and out as strings because that is what the SQL path returns and
    what every caller above it already handles. Converting here rather than
    changing the callers keeps this a swap of one function's implementation
    rather than a change to the shape of a traversal, which is what makes the
    parity test meaningful.
    """
    g = _open(conn, root, group_id, moment)
    if g is None:
        return None
    try:
        ids = []
        for n in nodes:
            try:
                ids.append(int(n))
            except (TypeError, ValueError):
                # A node id the CSR cannot even parse is a caller passing
                # something this layer does not model. Fall back rather than
                # silently dropping it from the frontier, which would shorten
                # a chain and look like an absence of causality.
                return None
        out = g.causal_step(ids, upstream=upstream, as_of=as_of)
        return [(str(e), str(a), str(b), h) for e, a, b, h in out]
    finally:
        g.close()


def contradictions(
    conn,
    root: Path | None,
    group_id: str,
    nodes: list[str],
    *,
    moment: int,
    as_of: int | None = None,
) -> list[str] | None:
    """`causality._contradictions`, from the CSR. None means use SQL."""
    g = _open(conn, root, group_id, moment)
    if g is None:
        return None
    try:
        ids = []
        for n in nodes:
            try:
                ids.append(int(n))
            except (TypeError, ValueError):
                return None
        return [str(e) for e in g.contradictions(ids, as_of=as_of)]
    finally:
        g.close()


__all__ = ["causal_step", "contradictions"]
