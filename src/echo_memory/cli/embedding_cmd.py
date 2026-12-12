"""echo-memory embedding: report and change the model behind the vectors.

The embedding columns were `vector(384)` from migration 0001 and `KNOWN_384`
refused anything else, so the model this store used was never a question with
more than one answer. `LocalEmbedder`'s own docstring has called the default
"a placeholder pending real quality tuning" since the first commit, and the
reason it stayed a placeholder is here: choosing differently meant a schema
change nobody had written.

This is that change, as a command rather than a migration, for the same reason
`reindex` is a command. Alembic runs SQL against a connection. This needs the
model, which is a download of a few hundred megabytes and several minutes of
inference over the store, and a schema upgrade that quietly depends on network
access is a worse thing than a long command.

## What it does, and why in that order

Changing width is not an `ALTER COLUMN ... TYPE`: pgvector will not cast a
384-vector to a 768-vector, and there is no sensible value it could produce if
it would. Every vector has to be recomputed. So:

    1. load the model             - fails here if the name or width is wrong,
                                    before anything has been touched
    2. read every active fact and every node
    3. embed them                 - the long part, batched
    4. in ONE transaction:
         drop the two HNSW indexes
         widen both columns
         write every vector back
         restore NOT NULL
         rebuild the two HNSW indexes
         record the model
    5. commit

Steps 1 to 3 touch nothing, so an interruption there costs only time. Step 4
is one transaction because partial progress is the failure this is built to
avoid: a store holding some vectors from one model and some from another does
not error, it ranks worse than either model alone, by an amount invisible
without running an eval. `reindex` chose the opposite trade for the opposite
reason - it cannot change the shape of anything, so a half-finished run there
is merely a half-finished run.

The transaction holds an ACCESS EXCLUSIVE lock on both embedding tables for
its duration, so writes block while it runs. That is correct rather than
unfortunate: a write landing mid-change would be a vector from the old model
in a column that is about to stop accepting it.

## What it does not do

Decide anything. Which model is best on a given store is a measurement, and
`eval` and `eval-external` are where it is made. This command exists so that
the measurement can be run at all.
"""

from __future__ import annotations

import sys

from echo_memory.index import maintain
from echo_memory.index.build import scopes as index_scopes
from echo_memory.ingestion.embeddings import (
    KNOWN_MODELS,
    configured_model,
    spec_for,
)
from echo_memory.ingestion.write_episode import embedding_text

#: Texts embedded per forward pass. The same compromise `reindex` makes, for
#: the same reason: one call for the whole store would be fastest and would
#: also mean no progress was visible for minutes.
BATCH = 64

_TABLES = (("public.fact_embedding", "edge_id"), ("public.node_embedding", "node_id"))


def column_width(conn, table: str, column: str = "embedding") -> int | None:
    """The declared dimension of a pgvector column, from the catalogue.

    `atttypmod` is where pgvector keeps it, and reading it rather than storing
    a copy is deliberate: the column's own declaration cannot disagree with
    itself. Returns None if the column is not there, which is what an
    unmigrated store looks like.
    """
    row = conn.execute(
        """SELECT a.atttypmod
             FROM pg_attribute a
             JOIN pg_class c ON c.oid = a.attrelid
             JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname || '.' || c.relname = %s
              AND a.attname = %s
              AND NOT a.attisdropped""",
        (table, column),
    ).fetchone()
    return int(row[0]) if row and row[0] and row[0] > 0 else None


def recorded_model(conn) -> dict | None:
    """What migration 0039's row says produced the vectors now in the store."""
    row = conn.execute(
        "SELECT model, set_at, reembedded_at FROM public.embedding_model LIMIT 1"
    ).fetchone()
    if not row:
        return None
    return {"model": row[0], "set_at": row[1], "reembedded_at": row[2]}


def status(conn) -> dict:
    """Everything `show` reports, and everything `set` checks before starting."""
    stored = recorded_model(conn)
    running = configured_model()
    widths = {t: column_width(conn, t) for t, _ in _TABLES}
    facts = conn.execute("SELECT count(*) FROM public.fact_embedding").fetchone()[0]
    nodes = conn.execute("SELECT count(*) FROM public.node_embedding").fetchone()[0]
    return {
        "stored": stored,
        "running": running,
        "running_spec": KNOWN_MODELS.get(running),
        "widths": widths,
        "facts": int(facts),
        "nodes": int(nodes),
    }


def _active_facts(conn) -> list[tuple[str, str]]:
    """(edge_id, text to embed) for every fact a query can still reach.

    Retired facts are skipped for the reason `reindex` skips them: nothing
    retrieves them, so re-embedding them spends model time on rows no query
    will rank. They keep their old vectors, which are the wrong width - which
    is why the column stays nullable for them and why `NOT NULL` is NOT
    restored when any retired row exists. See `_reembed`.
    """
    rows = conn.execute(
        """SELECT e.edge_id::text, a.name, b.name, e.fact
             FROM public.graph_edge e
             JOIN public.graph_node a ON a.node_id = e.start_id
             JOIN public.graph_node b ON b.node_id = e.end_id
            WHERE e.t_invalid IS NULL
            ORDER BY e.edge_id"""
    ).fetchall()
    # No `.strip('"')` on any of these. That was removing the quotes agtype
    # wrapped a string in; these are text columns and a fact whose text really
    # does start and end with a quote would lose it.
    return [
        (str(edge_id), embedding_text(a, b, fact))
        for edge_id, a, b, fact in rows
    ]


def _all_nodes(conn) -> list[tuple[str, str]]:
    """(node_id, name). A node's embedded text is its name; see `_create_node`."""
    rows = conn.execute(
        "SELECT node_id::text, name FROM public.graph_node ORDER BY node_id"
    ).fetchall()
    return [(str(nid), name) for nid, name in rows]


def _embed_all(embedder, items: list[tuple[str, str]], progress=None) -> list[list[float]]:
    out: list[list[float]] = []
    for offset in range(0, len(items), BATCH):
        chunk = items[offset:offset + BATCH]
        out.extend(embedder.embed_many([text for _, text in chunk]))
        if progress:
            progress(len(out), len(items))
    return out


def set_model(conn, embedder, model: str, progress=None) -> dict:
    """Widen both columns to `model` and re-embed everything into them.

    `embedder` is passed in already configured for `model`, and its own load
    has verified that the model really produces the width the table claims.
    """
    spec = spec_for(model)

    facts = _active_facts(conn)
    nodes = _all_nodes(conn)
    stale_facts = conn.execute(
        "SELECT count(*) FROM public.fact_embedding"
    ).fetchone()[0] - len(facts)

    fact_vectors = _embed_all(embedder, facts, progress)
    node_vectors = _embed_all(embedder, nodes, progress)

    with conn.transaction():
        conn.execute("DROP INDEX IF EXISTS public.fact_embedding_hnsw_idx")
        conn.execute("DROP INDEX IF EXISTS public.node_embedding_hnsw_idx")

        for table, _ in _TABLES:
            # NULL first, then widen. pgvector checks the typmod of existing
            # values on an ALTER, and there is no cast from one width to
            # another - which is correct, because there is no honest value it
            # could produce. Dropping NOT NULL is what makes the intermediate
            # state expressible at all.
            conn.execute(f"ALTER TABLE {table} ALTER COLUMN embedding DROP NOT NULL")
            conn.execute(f"UPDATE {table} SET embedding = NULL")
            conn.execute(
                f"ALTER TABLE {table} ALTER COLUMN embedding TYPE vector({spec.dim})"
            )

        for (edge_id, _), vector in zip(facts, fact_vectors, strict=True):
            conn.execute(
                "UPDATE public.fact_embedding SET embedding = %s "
                "WHERE edge_id = %s::bigint",
                (vector, edge_id),
            )
        for (node_id, _), vector in zip(nodes, node_vectors, strict=True):
            conn.execute(
                "UPDATE public.node_embedding SET embedding = %s "
                "WHERE node_id = %s::bigint",
                (vector, node_id),
            )

        # A retired fact keeps a row and gets no new vector, so the column
        # cannot go back to NOT NULL while one exists. Saying so is better
        # than either re-embedding rows no query reads or deleting history to
        # tidy a constraint.
        conn.execute("DELETE FROM public.node_embedding WHERE embedding IS NULL")
        if not stale_facts:
            conn.execute(
                "ALTER TABLE public.fact_embedding ALTER COLUMN embedding SET NOT NULL"
            )
        conn.execute(
            "ALTER TABLE public.node_embedding ALTER COLUMN embedding SET NOT NULL"
        )

        conn.execute(
            "CREATE INDEX fact_embedding_hnsw_idx ON public.fact_embedding "
            "USING hnsw (embedding vector_ip_ops)"
        )
        conn.execute(
            "CREATE INDEX node_embedding_hnsw_idx ON public.node_embedding "
            "USING hnsw (embedding vector_ip_ops)"
        )

        conn.execute(
            "UPDATE public.embedding_model "
            "SET model = %s, set_at = now(), reembedded_at = now()",
            (model,),
        )

    # AFTER the transaction, deliberately, for two reasons. `build_scope`
    # opens its snapshot with SET TRANSACTION ISOLATION LEVEL, which Postgres
    # refuses once a transaction has run a statement; and a segment built
    # inside the write would describe data a rollback could still erase.
    #
    # Every segment on disk now holds vectors from the OLD model, and at a
    # changed dimension it holds vectors of the wrong WIDTH. The staleness
    # delta counts validity columns, which a model change does not move, so
    # nothing would ever rebuild them.
    rebuilt = maintain.rebuild_after_reembed(
        conn, [group_id for group_id, _ in index_scopes(conn)]
    )

    return {
        "model": model,
        "dim": spec.dim,
        "max_tokens": spec.max_tokens,
        "facts": len(facts),
        "nodes": len(nodes),
        "segments": rebuilt,
        "retired_without_vectors": int(stale_facts),
    }


def render_status(s: dict) -> str:
    stored = s["stored"]
    lines = ["Embedding model", ""]
    if stored:
        lines.append(f"  stored vectors   {stored['model']}")
    else:
        lines.append("  stored vectors   unrecorded (store predates migration 0039)")
    spec = s["running_spec"]
    shape = f"{spec.dim}d, {spec.max_tokens} tokens" if spec else "unknown shape"
    lines.append(f"  configured       {s['running']}  ({shape})")
    for table, width in s["widths"].items():
        lines.append(f"  {table:<30} vector({width})" if width else f"  {table:<30} absent")
    lines.append(f"  rows             {s['facts']} fact, {s['nodes']} node")
    lines.append("")

    if stored and stored["model"] != s["running"]:
        lines += [
            f"  MISMATCH: the vectors were written by {stored['model']} and this",
            f"  process is configured for {s['running']}. Vectors from two models in",
            "  one column do not error; they rank worse than either model alone.",
            f"  Run `echo-memory embedding set {s['running']}`.",
            "",
        ]
    elif spec and any(w and w != spec.dim for w in s["widths"].values()):
        lines += [
            f"  MISMATCH: {s['running']} produces {spec.dim}-dimension vectors and the",
            "  columns are a different width. Writes will fail.",
            f"  Run `echo-memory embedding set {s['running']}`.",
            "",
        ]
    return "\n".join(lines) + "\n"


def render_set(result: dict) -> str:
    out = [
        (
            f"Now embedding with {result['model']} "
            f"({result['dim']}d, {result['max_tokens']} tokens)."
        ),
        f"Re-embedded {result['facts']} active fact(s) and {result['nodes']} node(s).",
    ]
    if result["retired_without_vectors"]:
        out.append(
            f"{result['retired_without_vectors']} retired fact(s) hold no vector: "
            "nothing retrieves them, so they were not re-embedded and the column "
            "stays nullable."
        )
    out += [
        "",
        (
            f"Set {MODEL_ENV_NAME}={result['model']} wherever this store is served, "
            "or the next write uses the old model again."
        ),
        "Run `echo-memory eval --shape prose` to see what it did to retrieval.",
    ]
    return "\n".join(out) + "\n"


MODEL_ENV_NAME = "ECHO_MEMORY_EMBEDDING_MODEL"


def run(args, config, conn) -> int:
    if args.embedding_command == "show":
        print(render_status(status(conn)), end="")
        return 0

    model = args.model
    try:
        spec = spec_for(model)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    s = status(conn)
    current = s["widths"]["public.fact_embedding"]
    if current == spec.dim and s["stored"] and s["stored"]["model"] == model:
        print(
            f"Already on {model} at {spec.dim} dimensions. Nothing to do.\n"
            f"Pass --force to re-embed anyway (after an interrupted run, or "
            f"when the embedded text has changed).\n",
            end="",
        )
        if not args.force:
            return 0

    if not args.yes:
        print(
            f"This rewrites both embedding columns to vector({spec.dim}) and "
            f"re-embeds\n{s['facts']} fact(s) and {s['nodes']} node(s) with "
            f"{model}.\n\n"
            "Writes to this store block while it runs, and the old vectors are "
            "not recoverable\nfrom the new ones. Take a backup first.\n\n"
            "Re-run with --yes to proceed.\n",
            end="",
        )
        return 1

    # The embedder has to be the NEW model, whatever the environment says, or
    # this command would widen the columns and fill them from the old one.
    import os

    os.environ[MODEL_ENV_NAME] = model
    from echo_memory.ingestion.embeddings import LocalEmbedder

    embedder = LocalEmbedder()
    try:
        embedder.warm()
    except Exception as exc:  # noqa: BLE001 - the message is the whole point
        print(f"error: could not load {model}: {exc}", file=sys.stderr)
        return 1

    def progress(done: int, total: int) -> None:
        if total:
            print(f"\r  embedding {done}/{total}", end="", file=sys.stderr, flush=True)

    result = set_model(conn, embedder, model, progress)
    print(file=sys.stderr)
    print(render_set(result), end="")
    return 0


def add_parser(sub) -> None:
    parser = sub.add_parser(
        "embedding",
        help="report or change the model behind this store's vectors",
    )
    commands = parser.add_subparsers(dest="embedding_command", required=True)
    commands.add_parser(
        "show", help="which model wrote the vectors, and what this process is set to"
    )
    setter = commands.add_parser(
        "set",
        help="change the model, widening both embedding columns and re-embedding",
    )
    setter.add_argument("model", help=f"one of: {', '.join(sorted(KNOWN_MODELS))}")
    setter.add_argument(
        "--yes", action="store_true",
        help="proceed without the confirmation prompt",
    )
    setter.add_argument(
        "--force", action="store_true",
        help="re-embed even when the store already reports this model",
    )
