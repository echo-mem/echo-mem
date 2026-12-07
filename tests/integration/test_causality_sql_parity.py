"""The relational causality reads must answer what the AGE reads answered.

Migration 0039 set the rule for moving a reader: "one subsystem at a time,
each with a parity test against the AGE answer." This is that test for
`retrieval/causality.py`.

The AGE statements are held here VERBATIM rather than imported, deliberately.
Once `causality.py` is rewritten its own copy is gone, and a parity test that
imported it would be comparing the new query against itself - which is
exactly how `test_trace_cause_through_graph.py` managed to pass 16 times
while the CSR served nothing. A frozen copy is the only thing that can still
disagree.

When AGE is dropped these go with it. Until then they are the oracle.
"""

from __future__ import annotations

from hash_embedder import HashEmbedder

from echo_memory.infra.db import GRAPH_NAME as GRAPH
from echo_memory.infra.db import connect
from echo_memory.ingestion.write_episode import write_episode
from echo_memory.retrieval import causality

GROUP = "causality-parity"

# A chain plus a contradiction plus an unrelated island, so the comparison
# has something to get wrong in each direction.
CHAIN = [
    ("a deploy dropped max_connections", "the pool exhausted", "led_to"),
    ("the pool exhausted", "checkout timed out", "led_to"),
    ("checkout timed out", "the Friday revenue dip", "caused_by"),
    ("a stale cache entry", "the Friday revenue dip", "contradicts"),
    ("an unrelated migration", "a quiet afternoon", "led_to"),
]


def _seed(conn):
    e = HashEmbedder()
    for i, (src, tgt, hint) in enumerate(CHAIN):
        write_episode(
            conn, GROUP, f"cp-{i}",
            [{"name": src, "type": "event"}, {"name": tgt, "type": "outcome"}],
            [{"source": src, "target": tgt, "relation_type": "caused",
              "confidence": "extracted", "causal_hint": hint,
              "fact": f"{src} -> {tgt}"}],
            {}, e, assume_new=True,
        )
    return e


def _all_nodes(conn):
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT node_id FROM public.graph_node WHERE group_id = %s ORDER BY node_id",
            (GROUP,),
        ).fetchall()
    ]


# --- the frozen AGE originals -------------------------------------------

def _age_node_names(conn, node_ids):
    rows = conn.execute(
        f"""SELECT n.id::text, (n.properties ->> '"name"'::agtype)
            FROM {GRAPH}."Node" n
            WHERE n.id = ANY(SELECT unnest(%s::text[])::graphid)
              AND (n.properties ->> '"group_id"'::agtype) = %s""",
        (list(node_ids), GROUP),
    ).fetchall()
    return {str(nid): name for nid, name in rows}


def _age_causal_step(conn, nodes, upstream):
    source_is_cause = list(causality.CAUSE_IS_SOURCE)
    cause = """CASE WHEN (e.properties ->> '"causal_hint"'::agtype) = ANY(%s)
                    THEN e.start_id ELSE e.end_id END"""
    effect = """CASE WHEN (e.properties ->> '"causal_hint"'::agtype) = ANY(%s)
                     THEN e.end_id ELSE e.start_id END"""
    known, wanted = (effect, cause) if upstream else (cause, effect)
    rows = conn.execute(
        f"""SELECT e.id::text,
                   ({known})::text AS from_node,
                   ({wanted})::text AS to_node,
                   (e.properties ->> '"causal_hint"'::agtype) AS hint
            FROM {GRAPH}."FACT" e
            WHERE (e.properties ->> '"group_id"'::agtype) = %s
              AND (e.properties ->> '"t_invalid"'::agtype) IS NULL
              AND (e.properties ->> '"causal_hint"'::agtype) IS NOT NULL
              AND (e.properties ->> '"causal_hint"'::agtype) <> 'contradicts'
              AND ({known})::text = ANY(%s)
            ORDER BY e.id""",
        (source_is_cause, source_is_cause, GROUP, source_is_cause, list(nodes)),
    ).fetchall()
    return [(str(a), str(b), str(c), d) for a, b, c, d in rows]


def _age_contradictions(conn, nodes):
    rows = conn.execute(
        f"""SELECT e.id::text
            FROM {GRAPH}."FACT" e
            WHERE (e.properties ->> '"group_id"'::agtype) = %s
              AND (e.properties ->> '"t_invalid"'::agtype) IS NULL
              AND (e.properties ->> '"causal_hint"'::agtype) = 'contradicts'
              AND (e.start_id::text = ANY(%s) OR e.end_id::text = ANY(%s))
            ORDER BY e.id""",
        (GROUP, list(nodes), list(nodes)),
    ).fetchall()
    return [str(e) for (e,) in rows]


# --- the comparisons ------------------------------------------------------

def test_node_names_match(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes = _all_nodes(conn)
        # Seven, not ten: entity resolution folds the repeated endpoint.
        assert len(nodes) >= 7, f"thin fixture: {len(nodes)} nodes"
        assert causality._node_names(conn, GROUP, nodes) == _age_node_names(conn, nodes)


def test_causal_step_matches_in_both_directions_from_every_frontier(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes = _all_nodes(conn)
        checked = 0
        for upstream in (True, False):
            # every single node, then the whole set, then every adjacent pair
            frontiers = [[n] for n in nodes] + [nodes]
            frontiers += [nodes[i : i + 2] for i in range(len(nodes) - 1)]
            for frontier in frontiers:
                got = causality._causal_step(conn, GROUP, frontier, upstream)
                want = _age_causal_step(conn, frontier, upstream)
                assert got == want, (upstream, frontier, got, want)
                checked += 1
        assert checked > 20, f"only {checked} comparisons"


def test_contradictions_match_from_every_frontier(migrated_db):
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes = _all_nodes(conn)
        hits = 0
        for frontier in [[n] for n in nodes] + [nodes]:
            got = causality._contradictions(conn, GROUP, frontier)
            want = _age_contradictions(conn, frontier)
            assert got == want, (frontier, got, want)
            hits += len(want)
        assert hits > 0, "the fixture produced no contradiction; nothing was compared"


def test_the_ordering_is_the_same_and_is_not_text_ordering(migrated_db):
    """`ORDER BY e.id` is integer order. `ORDER BY edge_id::text` is not -
    text sorts 10 before 9 - and several callers describe this ordering as
    "arbitrary but FIXED" because published eval numbers depend on it."""
    with connect(migrated_db) as conn:
        _seed(conn)
        nodes = _all_nodes(conn)
        got = [r[0] for r in causality._causal_step(conn, GROUP, nodes, False)]
        assert got == sorted(got, key=int), f"not in integer id order: {got}"
