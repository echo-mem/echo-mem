"""Personalised PageRank over the entities a query named, as a ranked list.

## The measurement this exists to answer

The path channel (`retrieval/paths.py`) shipped for `multihop` and returns
nothing on the other three shapes, by design: it declines a query naming fewer
than two entities, and two that already share an edge. What it deliberately
does not serve is `entity_single`, a query naming one entity, where the useful
question is associative rather than relational: "what else is near this?"

That is the case Personalised PageRank was named for, in the design doc's v1b
statement and in `paths.py` itself:

    PPR is the right tool for the general associative case, "what else is
    near this", and that case is `entity_single`, where expansion has
    already measured at -0.099.

The bar is that -0.099. The one hop graph expansion scored -0.099 MRR on
`entity_single` (95% CI [-0.135, -0.062], 2026-09-22 ablation), and it is the
third expansion experiment in this project to be rejected for diluting the
queries a single fact answers. Shipping MRR on the 0.7.0 store (n=259) is
0.698 for `entity_single`, against 0.734 entity_pair, 0.975 prose and 0.327
multihop. This channel exists to produce the PPR row of that table, on all
four shapes, and it ships **off by default** until that row is positive. A
negative row is a result too: it retires the candidate mechanism with a
number instead of an absence.

## Seeds: entities the query named, not facts the vector channel found

Two choices here were made by the design doc's own review, and both are
load-bearing:

    RRF's PPR seed isn't independent of the vector ranker unless seeded
    from entity links, not vector top-K; hub nodes dominate every PPR
    result regardless of seed unless ranked by lift over plain PageRank.

Seeding from the content channels' top facts (the way the graph hop does)
would make this list a rearrangement of the vector list's own opinion, and
RRF would then count that opinion twice. So the teleport set is the nodes
whose names appear in the query, resolved by `paths.named_nodes`: exact
lexical containment with word boundaries, the same router the path channel
uses, not embedding similarity. A query naming no node in this scope gets no
seeds and this channel returns nothing, which is the ordinary prose case.

The hub warning is recorded rather than implemented, deliberately. Ranking
nodes by lift over plain PageRank (personalised score divided by the
uniform-teleport score) is the fix the review names for a hub outranking
everything near every seed. It is also a second ranking with its own
behaviour to measure, and the first question is whether raw PPR clears
-0.099 at all. Adding the lift before that number exists would leave nobody
able to say which of the two moved it. `alpha` and the fusion weight are the
knobs the ablation already has; lift is the named next variant if the raw
row is negative in the hub shape.

## How a node ranking becomes a fact ranking

PPR ranks nodes. Retrieval returns facts, which are edges, so the channel
scores an edge by the sum of its endpoints' scores: an edge joining two
nodes near the seeds outranks an edge joining one near node to a far one,
which outranks an edge in neither node's neighbourhood. Disconnected edges
score exactly zero and are not returned.

The sum is what makes this channel different from the hop on `entity_single`.
The hop seeds from facts, excludes the seed facts themselves, and returns
their neighbours in edge-id order within a seed rank. Here the seed fact of
an `entity_single` question IS incident to the seed node, so it is a
candidate, ranked against the seed's other facts by how near its far
endpoint sits. Excluding seed-incident edges would make the channel unable
to help the shape it was built for.

A leaf seed need not score above its sole neighbour: it passes all of its
flow there, while the neighbour splits its own, so the neighbour can rank
first among nodes. On a line out of the seed the seed-incident edge still
leads the fact list, because it sums the two highest endpoints.

Ties break on edge id, raised to an ordering rather than left to row order:
edge id is arbitrary as relevance and FIXED, so a rerun of the eval scores
the same thing twice. The same reasoning `paths.py` and `_graph_candidates`
record.

## What it refuses to do

**It never leaves the scope, and never returns a superseded fact.** The edge
pull filters on `group_id` and carries `live_clause`, so `as_of` and
`known_at` bound the walk exactly as they bound the content channels. A PPR
list fused with as-of answers but computed over today's graph would be two
states of knowledge in one answer.

**It declines rather than truncates a graph too large to walk.** Power
iteration here is over the whole live scope graph, pulled in one bulk query
(the shape the design doc describes for PPR). Past `MAX_GRAPH_EDGES` that
pull per query stops being a retrieval step and becomes the query. The
channel returns nothing there instead of walking the first N edges by id,
which would rank a prefix of the store and call it the neighbourhood.

**Self-loops are not steps.** A fact from a node to itself contributes no
transition and no candidate, matching `paths.py` and the eval harness,
which skip self-loops because a one-word query measures nothing.

## Cost and shape

One node lookup (`named_nodes`), one bulk edge pull bounded by
`MAX_GRAPH_EDGES`, then power iteration in memory: `alpha=0.85` contracts
the L1 error by 0.85 a pass, so 100 passes is far past the 1e-6 tolerance on
any graph this channel will run on. Hand-rolled rather than networkx, for
the reason `graph/communities.py` records: networkx is not a declared
dependency of this package, and thirty lines of deterministic power
iteration do not justify adding one. The design doc named networkx's
`personalized_pagerank`; it also named, in the same review, that its
`PowerIterationFailedConvergence` arrived uncaught. Here non-convergence
within the iteration cap returns the last iterate rather than raising into
a read.

Multi-edges count with multiplicity: two live facts between the same pair
of entities are two transitions, because they are two facts and probability mass
arriving over either one is real either way.
"""

from __future__ import annotations

# Restart probability is 1 - alpha. 0.85 is the conventional PageRank damping
# and the value the design doc's review quotes (`alpha=.85`); it is a starting
# point for the ablation to move, not a measured constant.
DEFAULT_ALPHA = 0.85

#: Power iteration passes. At alpha=0.85 the L1 error contracts by 0.85 per
#: pass, so 100 passes bounds it near 1e-7: the cap is a guarantee of
#: termination, not the stopping rule.
MAX_ITERATIONS = 100

#: L1 distance between successive iterates at which the ranking is settled.
TOLERANCE = 1e-6

#: Live edges pulled per query, past which this channel declines. See the
#: module docstring: a truncated walk ranks a prefix of the store.
MAX_GRAPH_EDGES = 20000


def _check_alpha(alpha: float) -> None:
    if not 0.0 < alpha < 1.0:
        # Outside (0, 1) there is no restart distribution to converge to:
        # alpha=0 is teleport-only (the seeds, ranked arbitrarily below
        # themselves) and alpha=1 never personalises. Refused rather than
        # silently clamped, because a clamp would report a measurement of a
        # different channel than the one named.
        raise ValueError(
            f"alpha={alpha!r} is outside (0, 1): PPR needs a restart "
            f"probability strictly between teleport-only and follow-only"
        )


def _id_key(edge_id: str) -> tuple[int, int | str]:
    try:
        return (0, int(edge_id))
    except (TypeError, ValueError):
        return (1, str(edge_id))


def adjacency_from_edges(edges) -> dict[str, list[str]]:
    """Undirected neighbour lists, with multiplicity, self-loops dropped.

    An associative walk follows a fact in either direction: the edge is
    stored source-to-target, but "near" does not respect that arrow, and a
    directed walk would make a node's score depend on which end of each
    stored fact it happened to be written at. Neighbour lists are sorted so
    iteration order is fixed rather than an artefact of row order.
    """
    adjacency: dict[str, list[str]] = {}
    for start, end in edges:
        start, end = str(start), str(end)
        if start == end:
            continue
        adjacency.setdefault(start, []).append(end)
        adjacency.setdefault(end, []).append(start)
    return {node: sorted(neighbours) for node, neighbours in adjacency.items()}


def personalised_pagerank(
    adjacency: dict[str, list[str]],
    seeds,
    alpha: float = DEFAULT_ALPHA,
    max_iterations: int = MAX_ITERATIONS,
    tolerance: float = TOLERANCE,
) -> dict[str, float]:
    """Node scores by proximity to `seeds`, summing to 1.

    `adjacency` maps a node to its neighbours (both directions, multiplicity
    preserved, as `adjacency_from_edges` builds it). `seeds` is the teleport
    set, weighted uniformly: a query naming two entities restarts to either
    with equal probability, which is the associative reading of "near this"
    for a two-entity question.

    Dangling nodes (a seed with no live edge, or a node left with no
    neighbours once self-loops are dropped) redistribute their mass to the teleport set,
    which is the standard handling and keeps the vector normalised instead
    of leaking probability out of the graph the walk cannot leave.
    """
    _check_alpha(alpha)
    seed_set = sorted({str(s) for s in seeds})
    if not seed_set:
        return {}
    nodes = sorted(
        set(adjacency)
        | {str(n) for neighbours in adjacency.values() for n in neighbours}
        | set(seed_set)
    )
    teleport = {node: 0.0 for node in nodes}
    share = 1.0 / len(seed_set)
    for seed in seed_set:
        teleport[seed] = share
    scores = dict(teleport)
    restart = 1.0 - alpha
    for _ in range(max_iterations):
        dangling = sum(
            scores[node] for node in nodes if not adjacency.get(node)
        )
        nxt = {
            node: restart * teleport[node] + alpha * dangling * teleport[node]
            for node in nodes
        }
        for node in nodes:
            neighbours = adjacency.get(node) or ()
            if not neighbours:
                continue
            flow = alpha * scores[node] / len(neighbours)
            for neighbour in neighbours:
                nxt[str(neighbour)] += flow
        delta = sum(abs(nxt[node] - scores[node]) for node in nodes)
        scores = nxt
        if delta < tolerance:
            break
    return scores


def rank_edges(edges, scores: dict[str, float], limit: int) -> list[str]:
    """Edge ids by summed endpoint score, best first, ties by edge id.

    `edges` is (edge_id, start, end) triples. An edge whose endpoints both
    score zero -- in a component the seeds cannot reach, or against a score
    map that never saw it -- is not ranked at all: appending it below the
    positive scores would hand the fusion a fact proximity says nothing
    about, which is the dilution failure in a new shape.
    """
    scored: list[tuple[float, str]] = []
    for edge_id, start, end in edges:
        start, end = str(start), str(end)
        if start == end:
            continue
        total = scores.get(start, 0.0) + scores.get(end, 0.0)
        if total > 0.0:
            scored.append((total, str(edge_id)))
    scored.sort(key=lambda item: (-item[0], _id_key(item[1])))
    return [edge_id for _, edge_id in scored[:limit]]


def _live(alias: str, as_of: int | None, known_at: int | None = None) -> str:
    # Deferred: query_memory imports this module, so a top level import the
    # other way is a cycle. Same reasoning as paths.py.
    from echo_memory.retrieval.query_memory import live_clause_sql

    return live_clause_sql(alias, as_of, known_at)


def candidates(
    conn,
    group_id: str,
    query: str,
    limit: int,
    as_of: int | None = None,
    known_at: int | None = None,
    alpha: float = DEFAULT_ALPHA,
) -> list[str]:
    """Edge ids ranked by proximity to the entities this query named.

    The seeds are `paths.named_nodes`, so this channel declines exactly
    where that router declines: a query naming no entity in this scope
    returns [] before any edge is pulled. It does not decline the pair the
    path channel declines, because a direct edge is a perfectly good
    associative answer; what it must not do on `entity_single`'s neighbours
    is repeat the hop's failure of returning everything touching the seed
    in arbitrary order, which is why the list is ordered by score and
    truncated at `limit` rather than expanded whole.
    """
    _check_alpha(alpha)
    # Imported here for the same cycle reason as _live: paths imports
    # query_memory lazily, and query_memory imports this module.
    from echo_memory.retrieval import paths

    seeds = paths.named_nodes(conn, group_id, query)
    if not seeds:
        return []
    live = _live("e", as_of, known_at)
    rows = conn.execute(
        f"""SELECT e.edge_id::text, e.start_id::text, e.end_id::text
              FROM public.graph_edge e
             WHERE e.group_id = %s
               AND {live}
             ORDER BY e.edge_id
             LIMIT %s""",
        (group_id, MAX_GRAPH_EDGES + 1),
    ).fetchall()
    if len(rows) > MAX_GRAPH_EDGES:
        return []
    edges = [(str(edge_id), str(start), str(end)) for edge_id, start, end in rows]
    if not edges:
        return []
    adjacency = adjacency_from_edges((start, end) for _, start, end in edges)
    scores = personalised_pagerank(adjacency, seeds, alpha=alpha)
    return rank_edges(edges, scores, limit)
