"""echo-memory reindex: re-embed every fact with the current embedding text.

Not a migration, deliberately. Alembic runs SQL against a connection; this
needs the embedding model, which is a 90MB download and several seconds of
work per thousand facts. Putting that in `init-db` would make a schema upgrade
silently depend on network access and turn a fast, safe operation into a slow
one that can fail halfway.

So it is a command you run when the embedding text changes, and the reason it
exists is that the embedding text just did: entity names are now prepended to
the fact before embedding, and a fact written before that carries a vector of
the fact alone. Mixed vectors do not error - they quietly rank worse than
either convention would on its own, which is the kind of failure nobody
notices.

Idempotent. Running it twice produces the same vectors, so it is safe to re-run
after an interrupted pass.
"""

from __future__ import annotations

from echo_memory.index import maintain
from echo_memory.ingestion.write_episode import embedding_text


def facts_needing_embedding(conn, group_ids: list[str]) -> list[tuple[str, str, str, str]]:
    """(edge_id, source_name, target_name, fact) for every active fact.

    Retired facts are skipped: nothing retrieves them, so re-embedding them
    spends model time on rows no query will ever rank.
    """
    rows = conn.execute(
        """SELECT e.edge_id::text, a.name, b.name, e.fact
             FROM public.graph_edge e
             JOIN public.graph_node a ON a.node_id = e.start_id
             JOIN public.graph_node b ON b.node_id = e.end_id
            WHERE e.group_id = ANY(%s) AND e.t_invalid IS NULL""",
        (list(group_ids),),
    ).fetchall()
    return [(edge_id, a, b, fact) for edge_id, a, b, fact in rows]


# Facts embedded per batch. The whole scope in one call would be faster still
# and would also mean an interrupted run had embedded everything and written
# nothing, which is the property this command is built around. A chunk is a
# compromise between the two, sized so progress still moves visibly.
BATCH = 25


def reindex(conn, group_ids: list[str], embedder, progress=None) -> dict:
    """Re-embed in place. One UPDATE per fact rather than a rebuild, so an
    interrupted run leaves a store that is partly reindexed rather than one
    with no vectors at all.

    Embedded in batches, written one at a time. The embedding was the whole
    cost: 290 facts took 2059.8 ms one call per text and 437.8 ms batched, 4.7x,
    and the gap grows with the store. The UPDATEs stay individual because the
    partial-progress guarantee above is worth more than the rest of the saving.
    """
    facts = facts_needing_embedding(conn, group_ids)
    updated = 0
    for offset in range(0, len(facts), BATCH):
        chunk = facts[offset:offset + BATCH]
        vectors = embedder.embed_many(
            [embedding_text(source, target, fact) for _, source, target, fact in chunk]
        )
        for (edge_id, _, _, _), vector in zip(chunk, vectors, strict=True):
            conn.execute(
                "UPDATE public.fact_embedding SET embedding = %s WHERE edge_id = %s::bigint",
                (vector, edge_id),
            )
            updated += 1
        if progress:
            progress(updated, len(facts))

    # The segment holds its own copy of every vector just replaced, and the
    # staleness delta cannot see an UPDATE that moved no validity column.
    # See maintain.rebuild_after_reembed for the measurement.
    rebuilt = maintain.rebuild_after_reembed(conn, group_ids) if updated else []
    return {"facts": len(facts), "updated": updated, "segments": rebuilt}


def render(result: dict) -> str:
    if not result["facts"]:
        return "nothing to reindex: this scope has no active facts.\n"
    return (
        f"Re-embedded {result['updated']} of {result['facts']} active fact(s) "
        f"with entity names included.\n"
        f"Run `echo-memory eval` to see what it did to retrieval.\n"
    )
