"""Keep migration 0039's tables matching AGE, one write at a time.

0039 copied the graph into `public.graph_node` and `public.graph_edge` and
deliberately stopped there, leaving the write path alone so that nothing
switched over at once. The consequence was that the copy froze at migration
time: `write_episode` kept writing to AGE only, Echo Graph projected a CSR
from a table that had stopped tracking its source, and `fresh_as_of(now)` was
therefore false on every live read, so the structure was correct and never
used.

This is the piece that was missing. Every statement that creates, changes or
removes a node or an edge calls one of these afterwards, inside the same
transaction, and the two halves stay in step.

Reconcile, not dual-write
-------------------------
The obvious shape is to pass the values along: write the node to AGE, then
insert the same values here. That needs the column mapping written out at
every call site, and fifteen copies of a mapping is fifteen chances for one
to drift - which is exactly the failure 0039's own docstring warns about for
the layout calculation.

So these take ids rather than values and re-read the row from AGE. One
mapping, in one place, identical to the backfill in 0039 because it was
copied from it. A caller cannot get the columns wrong because a caller never
names them.

It also makes the operation idempotent and correct for every verb. "Make the
mirror agree with AGE about these ids" is the right answer whether the id was
just created, just changed, or just deleted - the row is upserted if AGE has
it and removed if AGE does not. A caller that reconciles twice, or
reconciles an id nothing happened to, is harmless.

Why the operators are spelled out
---------------------------------
`->>` on an agtype and `=` on a graphid both live in `ag_catalog`, so these
statements would need `search_path` set to find them. This project has been
caught by a missing `search_path` twice, both times shipping, and once
blocking a live upgrade. `OPERATOR(ag_catalog.->>)` and
`::ag_catalog.agtype` name them outright, so the statement means the same
thing in any session and the whole class of failure is absent rather than
handled.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.logging import get_logger

_logger = get_logger(__name__)

_P = "OPERATOR(ag_catalog.->>)"
_AG = "::ag_catalog.agtype"

# One row per node AGE still has, by id. The aliases column arrives as a JSON
# array inside the property map and has to become a real text[]; reading it
# through SQL rather than through a decoder is why 0039 wrote it this way.
_NODE_UPSERT = f"""
INSERT INTO public.graph_node (node_id, group_id, name, type, aliases, extra)
SELECT n.id::text::bigint,
       n.properties {_P} '"group_id"'{_AG},
       n.properties {_P} '"name"'{_AG},
       COALESCE(n.properties {_P} '"type"'{_AG}, 'thing'),
       COALESCE(
           (SELECT array_agg(a)
              FROM jsonb_array_elements_text(
                  COALESCE((n.properties {_P} '"aliases"'{_AG})::jsonb, '[]'::jsonb)
              ) AS a),
           '{{}}'
       ),
       '{{}}'::jsonb
  FROM {GRAPH}."Node" n
 WHERE n.id = ANY(%s::text[]::ag_catalog.graphid[])
   AND n.properties OPERATOR(ag_catalog.->>) '"group_id"'::ag_catalog.agtype = %s
ON CONFLICT (node_id) DO UPDATE SET
    group_id = EXCLUDED.group_id,
    name     = EXCLUDED.name,
    type     = EXCLUDED.type,
    aliases  = EXCLUDED.aliases
"""

# `extra` is deliberately absent from the DO UPDATE list. It is this side's
# column, not a projection of anything in AGE, so a reconcile must not clear
# whatever a later change put there.

_NODE_FORGET = f"""
DELETE FROM public.graph_node
 WHERE node_id = ANY(%s::text[]::bigint[])
   AND group_id = %s
   AND NOT EXISTS (
       SELECT 1 FROM {GRAPH}."Node" n
        WHERE n.id = graph_node.node_id::text::ag_catalog.graphid)
"""

_EDGE_UPSERT = f"""
INSERT INTO public.graph_edge (
    edge_id, group_id, start_id, end_id, relation_type, fact,
    confidence, causal_hint, causal_hint_origin, t_valid, t_invalid,
    project, agent_id, provenance, extra
)
SELECT e.id::text::bigint,
       e.properties {_P} '"group_id"'{_AG},
       e.start_id::text::bigint,
       e.end_id::text::bigint,
       COALESCE(e.properties {_P} '"relation_type"'{_AG}, 'relates_to'),
       COALESCE(e.properties {_P} '"fact"'{_AG}, ''),
       COALESCE(e.properties {_P} '"confidence"'{_AG}, 'extracted'),
       e.properties {_P} '"causal_hint"'{_AG},
       e.properties {_P} '"causal_hint_origin"'{_AG},
       COALESCE((e.properties {_P} '"t_valid"'{_AG})::bigint, 0),
       (e.properties {_P} '"t_invalid"'{_AG})::bigint,
       e.properties {_P} '"project"'{_AG},
       e.properties {_P} '"agent_id"'{_AG},
       COALESCE((e.properties {_P} '"provenance"'{_AG})::jsonb, '{{}}'::jsonb),
       '{{}}'::jsonb
  FROM {GRAPH}."FACT" e
 WHERE e.id = ANY(%s::text[]::ag_catalog.graphid[])
   AND e.properties OPERATOR(ag_catalog.->>) '"group_id"'::ag_catalog.agtype = %s
   AND (e.properties OPERATOR(ag_catalog.->>) '"t_invalid"'::ag_catalog.agtype IS NULL) = %s
ON CONFLICT (edge_id) DO UPDATE SET
    group_id           = EXCLUDED.group_id,
    start_id           = EXCLUDED.start_id,
    end_id             = EXCLUDED.end_id,
    relation_type      = EXCLUDED.relation_type,
    fact               = EXCLUDED.fact,
    confidence         = EXCLUDED.confidence,
    causal_hint        = EXCLUDED.causal_hint,
    causal_hint_origin = EXCLUDED.causal_hint_origin,
    t_valid            = EXCLUDED.t_valid,
    t_invalid          = EXCLUDED.t_invalid,
    project            = EXCLUDED.project,
    agent_id           = EXCLUDED.agent_id,
    provenance         = EXCLUDED.provenance
"""

_EDGE_FORGET = f"""
DELETE FROM public.graph_edge
 WHERE edge_id = ANY(%s::text[]::bigint[])
   AND group_id = %s
   AND NOT EXISTS (
       SELECT 1 FROM {GRAPH}."FACT" e
        WHERE e.id = graph_edge.edge_id::text::ag_catalog.graphid)
"""


def _ids(values: Iterable[object]) -> list[str]:
    """Ids as text, which is how every caller already holds them.

    A graphid comes back from Cypher as agtype and is `str()`-ed at the call
    site; `::text::bigint` round-trips it losslessly, which is the property
    0039 relies on to preserve every id exactly. Passing text rather than int
    keeps one representation across the boundary instead of two.
    """
    return [str(v) for v in values if v is not None]


_BUMP_EPOCH = """
INSERT INTO public.group_state (group_id, graph_epoch)
VALUES (%s, 1)
ON CONFLICT (group_id) DO UPDATE
    SET graph_epoch = group_state.graph_epoch + 1
RETURNING graph_epoch
"""


def bump_epoch(conn, group_id: str) -> int:
    """Record that this scope's graph has moved.

    Echo Graph cannot patch a stale CSR the way Echo Index patches a stale
    ranking - one edge added since the build can join two components, and no
    post-filter invents a path. So the reader needs an exact answer to "has
    anything changed since the build", and this is it.

    It lives here, in the one function every change to `graph_node` and
    `graph_edge` passes through, rather than in each caller. Anything that
    does not bump it also did not change the tables, so the counter cannot
    drift from the thing it describes, and a writer added later gets this
    without knowing it exists.

    Deliberately NOT `write_episode_count`, which already exists and already
    counts: it counts `write_episode` alone, so a merge or a reattribution
    would leave the epoch unchanged and a stale CSR testing fresh. A structure
    that is never used is a missed optimisation; one that is used while stale
    is a wrong answer.
    """
    row = conn.execute(_BUMP_EPOCH, (group_id,)).fetchone()
    return int(row[0])


def current_epoch(conn, group_id: str) -> int:
    """This scope's epoch, or 0 for a scope nothing has written."""
    row = conn.execute(
        "SELECT graph_epoch FROM public.group_state WHERE group_id = %s", (group_id,)
    ).fetchone()
    return int(row[0]) if row else 0


def reconcile_nodes(conn, group_id: str, node_ids: Sequence[object]) -> None:
    """Make `graph_node` agree with AGE about these node ids, in this scope.

    The scope predicate is not decoration. Without it an id from another
    tenant would be reconciled here - harmlessly, because the row still lands
    under its true owner, the group_id being copied from AGE rather than from
    the caller - but `reconcile` would then bump THIS scope's epoch while the
    other scope's mirror moved. That scope's CSR would keep passing
    `matches_source` over a mirror that had changed underneath it, which is a
    stale read nobody can see. Scoping makes the function do what its name
    says instead of relying on every caller to pass ids it owns.
    """
    ids = _ids(node_ids)
    if not ids:
        return
    conn.execute(_NODE_UPSERT, (ids, group_id))
    conn.execute(_NODE_FORGET, (ids, group_id))


def reconcile_edges(conn, group_id: str, edge_ids: Sequence[object]) -> None:
    """Make `graph_edge` agree with AGE about these edge ids.

    Retirements first, then live edges. The order is load-bearing and the
    reason is `graph_edge_active_uniq`, which is
    `UNIQUE (group_id, start_id, end_id, relation_type) WHERE t_invalid IS
    NULL` - at most one live edge of a kind between two nodes.

    Supersession writes the replacement before retiring the original, so a
    reconcile handed both in one statement can insert the new live edge while
    the old one is still live in the mirror, and the index refuses it. AGE had
    no such index, so this failure does not exist on that side and no caller
    is expecting it. Splitting the pass guarantees the retirement lands first
    and the window never opens.

    This is the same collision an audit predicted for `cli/merge.py`, which it
    reaches by a different route - two live edges of the same kind between the
    same pair after a merge repoints one. That one needs a product decision;
    this one only needed an order.
    """
    ids = _ids(edge_ids)
    if not ids:
        return
    conn.execute(_EDGE_UPSERT, (ids, group_id, False))  # retired
    conn.execute(_EDGE_UPSERT, (ids, group_id, True))  # live
    conn.execute(_EDGE_FORGET, (ids, group_id))


def reconcile(
    conn,
    group_id: str,
    *,
    nodes: Sequence[object] = (),
    edges: Sequence[object] = (),
) -> None:
    """Both, in the order a delete needs.

    Edges before nodes when removing, because an edge row whose endpoint has
    already gone is a dangling reference, and `index/graph_build` refuses to
    project a CSR over one rather than inventing a node. The upserts do not
    care about order; the deletes do, and doing both here means a caller
    cannot get the order wrong by calling the two functions the other way
    round.
    """
    if not edges and not nodes:
        return
    if edges:
        reconcile_edges(conn, group_id, edges)
    if nodes:
        reconcile_nodes(conn, group_id, nodes)
    # After the tables, never before: a reader that saw the new epoch and the
    # old rows would rebuild from a graph that had not finished moving. Both
    # happen in one transaction, so the ordering only matters for the shape of
    # the argument, but the argument is the reason this is correct.
    bump_epoch(conn, group_id)


__all__ = [
    "bump_epoch",
    "current_epoch",
    "reconcile",
    "reconcile_edges",
    "reconcile_nodes",
]
