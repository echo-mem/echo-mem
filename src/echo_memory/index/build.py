"""Building Echo Index segments from Postgres.

Postgres is the system of record and a segment is a projection of it. Nothing
here is the only copy of anything, which is the property that makes the index
safe to adopt at all: every failure mode below resolves to "rebuild the
scope", never to "restore from backup".

The read is one REPEATABLE READ transaction, so every row in a segment comes
from a single consistent snapshot. A segment that mixed snapshots could hold a
fact's old vector beside its superseding fact's row, and the bitemporal filter
would then show both or neither depending on which half won.

Staleness is explicit, not avoided
----------------------------------
A segment is current as of its watermark and stale afterwards. A reader that
needs read-your-writes unions the segment with a Postgres query over the
window after it. That union is correct only if the window overlaps the
segment, so the watermark is recorded deliberately BEHIND the snapshot by
`WATERMARK_LAG`.

The reason is the one that catches everybody: a write transaction that began
before the snapshot and commits after it has a `t_valid` earlier than the
snapshot time, and is invisible to it. Recording the snapshot time as the
watermark would put that fact in neither half - not in the segment, because
the snapshot could not see it, and not in the delta, because its timestamp is
older than the watermark. Backdating the watermark makes the two halves
overlap instead of abut. An overlap is free: a fact appearing in both is
deduplicated by edge id, and a duplicate is cheap in a way a hole is not.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Final

import numpy as np

from echo_index.format import T_OPEN
from echo_index.search import Manifest, publish
from echo_memory.graph import epoch as graph_epoch
from echo_segment.errors import StoreError

GRAPH: Final = "echo_memory"

# How far behind the read snapshot a watermark is recorded. It has to exceed
# the longest write transaction that can be in flight, because that is exactly
# the window in which a fact can be committed-late and timestamped-early.
# Sixty seconds is far longer than any write path here - `write_episode` is a
# single statement plus an embedding - and the only cost of being generous is
# that the delta query scans a slightly wider window.
WATERMARK_LAG: Final = 60

# Confidence as a number, for the traversal cost function in Echo Graph, which
# needs `-log(conf)` to be a non-negative edge weight.
#
# These are ORDINAL, not probabilities. Nothing in the system has ever
# measured how often an "extracted" fact is true, and presenting one of these
# as a calibrated likelihood would be inventing a measurement. What they have
# to do is rank correctly and stay strictly inside (0, 1) so the logarithm is
# finite and positive, which is what makes Dijkstra correct over them.
CONFIDENCE_WEIGHT: Final = {
    "extracted": 0.9,
    "inferred": 0.6,
    "ambiguous": 0.3,
}
DEFAULT_CONFIDENCE: Final = 0.6

# Rows per fetch. The vectors dominate: 384 float4 plus row overhead is about
# 1.6 KB, so 4,096 rows is roughly 6 MB in flight, which keeps a large scope
# from being materialised twice (once in the cursor, once in the array).
FETCH_BATCH: Final = 4_096

_SCOPE_SQL: Final = """
    SELECT fe.edge_id    AS edge_id,
           fe.embedding  AS embedding,
           f.t_valid     AS t_valid,
           f.t_invalid   AS t_invalid,
           f.confidence  AS confidence
      FROM public.fact_embedding fe
      JOIN public.graph_edge f ON f.edge_id = fe.edge_id
     WHERE fe.group_id = %s
     ORDER BY fe.edge_id
"""

_SCOPES_SQL: Final = """
    SELECT group_id, count(*) FROM public.fact_embedding GROUP BY group_id
"""


class BuildError(StoreError):
    """A scope could not be projected into a segment.

    `StoreError`, not `RuntimeError`. `cli/index_cmd` catches
    `EchoIndexError` - which `index/errors.py` aliases to `StoreError` - so
    an operator building many scopes reads a list of what worked rather than
    a stack trace from the first failure. Deriving from `RuntimeError` put
    every failure this module raises outside that catch: a scope with no
    embeddings, and a dimension mismatch, both reached the user as a
    traceback.

    `echo_graph`'s `GraphBuildError` already subclasses `StoreError`, so the
    graph half of the same command behaved correctly while the vector half
    did not."""


def _as_vector(raw: object, dim: int | None) -> np.ndarray:
    """One embedding, as float32, however psycopg handed it over.

    With `pgvector.psycopg.register_vector` installed this is already an
    ndarray; without it, it is the text form `[0.1,-0.2,...]`. Both appear in
    practice - the CLI registers the adapter, an ad-hoc connection in a script
    may not - and a builder that only handled one would fail in exactly the
    environment nobody tests in.
    """
    if isinstance(raw, str):
        v = np.fromstring(raw.strip().lstrip("[").rstrip("]"), sep=",", dtype=np.float32)
    elif raw is None:
        raise BuildError("embedding is NULL; the column is NOT NULL, so this "
                         "means the join produced an unmatched row")
    elif hasattr(raw, "to_numpy"):
        # pgvector's own `Vector`, which is what `register_vector` returns and
        # therefore the most likely input in production. It does NOT satisfy
        # the array protocol - `np.asarray` on one raises "float() argument
        # must be a string or a real number" - so it needs naming explicitly.
        # Duck-typed rather than imported so this module does not depend on
        # pgvector, which is on its way out of the project.
        v = np.asarray(raw.to_numpy(), dtype=np.float32)
    else:
        try:
            v = np.asarray(raw, dtype=np.float32)
        except (TypeError, ValueError) as exc:
            raise BuildError(
                f"cannot read an embedding of type {type(raw).__name__}: {exc}"
            ) from exc
    v = np.ascontiguousarray(v.reshape(-1), dtype=np.float32)
    if dim is not None and v.shape != (dim,):
        raise BuildError(
            f"embedding has {v.shape[0]} dimensions, scope is {dim}. A scope "
            "whose rows disagree cannot be one segment."
        )
    return v


def build_scope(
    conn,
    root: Path,
    group_id: str,
    *,
    watermark: int | None = None,
    normalise: bool = True,
) -> Manifest:
    """Project one scope into a new segment and make it current.

    `normalise` divides each vector by its L2 norm. The encoder already emits
    unit vectors, so this is a no-op on well-formed data - but the index
    reports its scores as cosine similarity, and an unnormalised row would
    make that claim quietly false for one fact rather than loudly false for
    all of them. Normalising costs one pass over data already in memory.
    """
    if watermark is None:
        watermark = int(time.time()) - WATERMARK_LAG

    vectors: list[np.ndarray] = []
    edge_ids: list[int] = []
    t_valid: list[int] = []
    t_invalid: list[int] = []
    conf: list[float] = []
    dim: int | None = None

    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        # INSIDE the snapshot, before the rows, for the reason graph_build
        # states: read before the transaction and the version is older than
        # the data; read after and it is newer, and newer is the dangerous
        # direction, because a reader would believe a stale segment current.
        source_version = graph_epoch.current_epoch(conn, group_id)
        cur = conn.execute(_SCOPE_SQL, (group_id,))
        while rows := cur.fetchmany(FETCH_BATCH):
            for edge_id, embedding, tv, ti, confidence in rows:
                if embedding is None:
                    # A fact with no vector cannot be a vector-search result,
                    # so leaving it out of the segment matches what the SQL
                    # path already does: `ORDER BY embedding <#> %s` sorts a
                    # NULL last and the LIMIT never reaches it.
                    #
                    # These exist by design. `echo-memory embedding set`
                    # re-embeds ACTIVE facts only and documents that a
                    # retired fact keeps its row and gets no new vector, so
                    # the column cannot go back to NOT NULL while one exists.
                    # Before this, the first such row raised BuildError and
                    # took the whole scope's build with it.
                    continue
                v = _as_vector(embedding, dim)
                if dim is None:
                    dim = int(v.shape[0])
                vectors.append(v)
                edge_ids.append(int(edge_id))
                # A fact with no t_valid predates the column's backfill; it is
                # valid from the beginning of time rather than invalid, which
                # is what a NULL would become under a naive int() cast.
                t_valid.append(0 if tv is None else int(tv))
                # NULL means "not superseded". T_OPEN is the fixed-width
                # spelling of that, and it compares correctly under the same
                # `t_invalid > as_of` test the SQL applies.
                t_invalid.append(T_OPEN if ti is None else int(ti))
                conf.append(
                    CONFIDENCE_WEIGHT.get(
                        confidence or "", DEFAULT_CONFIDENCE
                    )
                )

    if dim is None:
        raise BuildError(
            f"scope {group_id!r} has no embeddings. Publishing an empty "
            "segment would need a dimension, and guessing one makes the next "
            "generation's mismatch look like corruption."
        )

    block = np.ascontiguousarray(np.stack(vectors), dtype=np.float32)
    if normalise:
        norms = np.linalg.norm(block, axis=1, keepdims=True)
        # A zero vector has no direction, so it has no cosine against
        # anything. Leaving the norm at 1 keeps its score at exactly 0.0,
        # which sorts last and is the honest answer; dividing would produce
        # NaN and poison the ranking of every other row through argpartition.
        norms[norms == 0] = 1.0
        block /= norms

    return publish(
        root,
        group_id,
        vectors=block,
        edge_ids=np.asarray(edge_ids, dtype=np.int64),
        t_valid=np.asarray(t_valid, dtype=np.int64),
        t_invalid=np.asarray(t_invalid, dtype=np.int64),
        conf=np.asarray(conf, dtype=np.float32),
        watermark=watermark,
        source_version=source_version,
    )


def scopes(conn) -> list[tuple[str, int]]:
    """Every scope that has embeddings, with its size. Largest first, so a
    build that is going to hit the scan ceiling hits it early rather than
    after an hour of small scopes."""
    rows = conn.execute(_SCOPES_SQL).fetchall()
    return sorted(((str(g), int(n)) for g, n in rows), key=lambda r: -r[1])


def build_all(conn, root: Path) -> list[Manifest]:
    """Project every scope. Returns one manifest per scope built."""
    return [build_scope(conn, root, group_id) for group_id, _ in scopes(conn)]


__all__ = [
    "CONFIDENCE_WEIGHT",
    "WATERMARK_LAG",
    "BuildError",
    "build_all",
    "build_scope",
    "scopes",
]
