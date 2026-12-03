"""Echo Index: the scoped, exact vector index.

The shape of the problem
------------------------
Every vector read echo-mem performs is scoped. `query_memory` asks for the
nearest facts *within one group_id*, never across the store. The live store's
scopes are 1082, 512 and 499 facts; the cloud's are around 500.

pgvector's HNSW index is built for the opposite shape - one large unfiltered
corpus - and the index we shipped made that mismatch explicit:

    CREATE INDEX fact_embedding_hnsw_idx
        ON fact_embedding USING hnsw (embedding vector_ip_ops)

No `group_id`. A global graph answering per-scope questions, which is the
filtered-ANN problem in its purest form: the index cannot see the predicate,
so Postgres either walks the graph and discards most of what it finds, or
iterates and pays for it. Measured at 0.05% selectivity, that cost two thirds
of the retrievable rows.

Echo Index removes the mismatch instead of tuning around it. One segment per
scope means the partition *is* the predicate, so there is no filtered search
to get wrong, and within a segment the answer is exact.

Why exact is not a compromise
-----------------------------
At these sizes approximation buys nothing. Measured 2026-12-03, 1,082 vectors,
warm cache: HNSW 0.29-0.32 ms, Postgres exact scan 0.31 ms, and the same
vectors as a contiguous float32 array 0.007 ms. An approximate index is
competing against seven microseconds.

What that buys, beyond speed, is that recall stops being a configuration
outcome. There is no `ef_search`, no `iterative_scan`, no build parameter and
no index to rebuild after a bulk load. `recall@k == 1.0` is a property of the
code path rather than a number that has to be re-measured whenever a setting
moves - which is the exact failure this project has now hit three times.

Where this stops working
------------------------
A flat scan is O(n) and the constant is small, not zero. Measured in numpy at
384 dims: 7 us at 1k, 141 us at 10k, 1.9 ms at 132k, 13.8 ms at 1M. Somewhere
around 200k vectors in a *single* scope the scan stops being free relative to
a 10 ms query, and the answer there is a finer partition, not an approximate
index: scopes are already the natural boundary and a scope that large is a
tenancy design problem showing up as a latency one.

`max_scan` makes that ceiling explicit rather than letting it arrive as a
gradual slowdown nobody attributes.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Self

import numpy as np

from echo_memory.index.segment import T_OPEN, Segment, SegmentError, write_segment

# The point at which a single scope's flat scan stops being negligible against
# a query budget measured in milliseconds. Crossing it is not an error - the
# scan still returns the right answer - but it is a signal that the scope
# wants splitting, so it is surfaced rather than absorbed.
DEFAULT_MAX_SCAN: Final = 200_000

MANIFEST_NAME: Final = "manifest.json"


class EchoIndexError(RuntimeError):
    """Something is wrong with an index directory, not with a query."""


@dataclass(frozen=True, slots=True)
class Hit:
    """One result. `score` is cosine similarity, directly comparable across
    queries - unlike a fusion score, which only means something within the one
    ranking that produced it."""

    edge_id: int
    score: float


@dataclass(frozen=True, slots=True)
class Manifest:
    """What generation a scope is currently on.

    `watermark` is the moment the segment was built, in the same second
    granularity the fact edges use. Anything written after it is not in the
    segment, so a reader that needs read-your-writes consults Postgres for the
    window `(watermark, now]` and unions the two. Recording it here rather
    than inferring it from the file's mtime keeps that contract independent of
    the filesystem's clock.
    """

    group_id: str
    generation: int
    segment: str
    n: int
    dim: int
    watermark: int

    def to_json(self) -> str:
        return json.dumps(
            {
                "group_id": self.group_id,
                "generation": self.generation,
                "segment": self.segment,
                "n": self.n,
                "dim": self.dim,
                "watermark": self.watermark,
            },
            indent=2,
            sort_keys=True,
        )

    @staticmethod
    def from_json(raw: str) -> Manifest:
        d = json.loads(raw)
        try:
            return Manifest(
                group_id=d["group_id"],
                generation=int(d["generation"]),
                segment=d["segment"],
                n=int(d["n"]),
                dim=int(d["dim"]),
                watermark=int(d["watermark"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EchoIndexError(f"unreadable manifest: {exc}") from exc


def scope_dir(root: Path, group_id: str) -> Path:
    """Where one scope's segments live.

    Named by a hash rather than the group_id itself. Group ids are opaque
    caller-supplied strings - the live store has `user:ayush:agent:claude-code`
    - and they contain separators, can exceed a filename limit, and on a
    case-insensitive filesystem two distinct scopes can collide. The real id
    is recorded inside the manifest, so a directory is still identifiable
    without reversing the hash.
    """
    digest = hashlib.sha256(group_id.encode("utf-8")).hexdigest()[:32]
    return root / digest


class ScopeIndex:
    """One scope's segment, opened for reading.

    Construct via `ScopeIndex.open`, which reads the manifest and maps the
    segment named by it. Holding one open holds a file mapping, so it is a
    context manager.
    """

    __slots__ = ("_segment", "manifest")

    def __init__(self, manifest: Manifest, segment: Segment) -> None:
        self.manifest = manifest
        self._segment = segment

    @classmethod
    def open(cls, root: Path, group_id: str) -> ScopeIndex | None:
        """The current generation, or None if this scope has never been built.

        None is not an error. A scope with no segment is the normal state
        between a scope's first write and its first build, and the caller's
        correct response is to fall back to Postgres, not to fail.
        """
        d = scope_dir(root, group_id)
        mpath = d / MANIFEST_NAME
        try:
            manifest = Manifest.from_json(mpath.read_text())
        except FileNotFoundError:
            return None
        spath = d / manifest.segment
        try:
            segment = Segment(spath)
        except FileNotFoundError as exc:
            raise EchoIndexError(
                f"manifest for {group_id!r} names {manifest.segment}, which is "
                f"missing. The index is derived; rebuild this scope."
            ) from exc
        if segment.n != manifest.n:
            raise EchoIndexError(
                f"manifest says n={manifest.n}, segment holds {segment.n}. "
                "Rebuild this scope."
            )
        return cls(manifest, segment)

    @property
    def n(self) -> int:
        return self._segment.n

    @property
    def dim(self) -> int:
        return self._segment.dim

    @property
    def watermark(self) -> int:
        return self.manifest.watermark

    @property
    def edge_ids(self) -> np.ndarray:
        """The scope's edge ids, in segment order and positionally aligned
        with `vectors`."""
        return self._segment.arrays.edge_ids

    @property
    def vectors(self) -> np.ndarray:
        """The scope's vector block, as a read-only memory-mapped view.

        Exposed because the alternative is callers reaching through `_segment`
        for it - a reindex check, a norm assertion, a dimension probe - and a
        private attribute that three callers already use is public with a
        misleading name on it.
        """
        return self._segment.arrays.vectors

    def search(
        self,
        query: np.ndarray,
        limit: int,
        *,
        as_of: int | None = None,
        floor: float | None = None,
        only: np.ndarray | None = None,
        max_scan: int = DEFAULT_MAX_SCAN,
    ) -> list[Hit]:
        """The nearest `limit` live facts, best first.

        `as_of` reads the scope as it stood at that moment: a fact counts when
        `t_valid <= as_of < t_invalid`. That is character-for-character the
        predicate the SQL path applies, which is the point - an as-of read
        that is merely *equivalent* to the SQL one is a second implementation
        of bitemporal semantics waiting to drift from the first. Passing None
        means "live now" and tests only `t_invalid == T_OPEN`, matching the
        SQL's `t_invalid IS NULL`.

        `floor` drops hits below a cosine similarity. `only` restricts to a
        set of edge ids.

        Ties break by edge_id ascending, reproducing the shipped ordering so
        two facts at an identical distance always resolve the same way.
        """
        if self.n > max_scan:
            raise EchoIndexError(
                f"scope {self.manifest.group_id!r} holds {self.n} vectors, over "
                f"the {max_scan} scan ceiling. A flat scan is still correct "
                f"here but no longer cheap (~{self.n / 1e6 * 13.8:.0f} ms); "
                f"split the scope or raise max_scan deliberately."
            )
        if limit <= 0 or self.n == 0:
            return []

        q = np.ascontiguousarray(query, dtype=np.float32)
        if q.shape != (self.dim,):
            raise EchoIndexError(
                f"query has shape {q.shape}, segment is {self.dim}-dimensional"
            )

        a = self._segment.arrays

        # One BLAS call over the whole scope. This is the entire search.
        scores = a.vectors @ q

        # Validity, applied to the scores rather than to the vectors: masking
        # first would mean building a compacted copy of the vector block on
        # every query, which costs more than the scan it would shorten.
        if as_of is None:
            live = a.t_invalid == T_OPEN
        else:
            live = (a.t_valid <= as_of) & (a.t_invalid > as_of)

        if only is not None:
            live &= np.isin(a.edge_ids, only)

        if floor is not None:
            live &= scores >= np.float32(floor)

        idx = np.flatnonzero(live)
        if idx.size == 0:
            return []

        picked = scores[idx]
        if idx.size > limit:
            # argpartition is O(n) against a sort's O(n log n), and at k=50
            # over a 1k scope the difference is small - but it is free, and it
            # keeps the scan's cost linear in the scope for every k.
            cut = np.argpartition(-picked, limit - 1)[:limit]
            idx = idx[cut]
            picked = scores[idx]

        order = np.lexsort((a.edge_ids[idx], -picked))
        idx = idx[order]
        return [
            Hit(edge_id=int(a.edge_ids[i]), score=float(scores[i])) for i in idx
        ]

    def close(self) -> None:
        self._segment.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def publish(
    root: Path,
    group_id: str,
    *,
    vectors: np.ndarray,
    edge_ids: np.ndarray,
    t_valid: np.ndarray,
    t_invalid: np.ndarray,
    conf: np.ndarray,
    watermark: int | None = None,
) -> Manifest:
    """Write a new generation for one scope and make it current.

    The segment is written first, under a name no manifest points at yet, and
    the manifest is swapped afterwards. A reader between the two sees the old
    generation, which is complete and correct - just not the newest. There is
    no window in which the manifest names a file that is not fully on disk.

    Readers already holding the previous generation keep working: their
    mapping survives the rename, and on POSIX it survives the unlink too. That
    is why old segments can be collected without coordinating with readers.
    """
    current = _read_manifest(root, group_id)
    generation = (current.generation + 1) if current else 1
    name = f"seg-{generation:06d}.eix"
    d = scope_dir(root, group_id)

    vectors = np.ascontiguousarray(vectors, dtype=np.float32)
    n = int(vectors.shape[0])
    dim = int(vectors.shape[1])

    write_segment(
        d / name,
        vectors=vectors,
        edge_ids=np.ascontiguousarray(edge_ids, dtype=np.int64),
        t_valid=np.ascontiguousarray(t_valid, dtype=np.int64),
        t_invalid=np.ascontiguousarray(t_invalid, dtype=np.int64),
        conf=np.ascontiguousarray(conf, dtype=np.float32),
    )

    manifest = Manifest(
        group_id=group_id,
        generation=generation,
        segment=name,
        n=n,
        dim=dim,
        watermark=int(time.time()) if watermark is None else int(watermark),
    )
    _write_manifest(d, manifest)
    return manifest


def collect(root: Path, group_id: str, *, keep: int = 1) -> list[str]:
    """Remove segments older than the current generation.

    `keep` generations behind the current one are left alone, because a reader
    that opened just before a publish is still mapping one of them. Unlinking
    a mapped file is safe on POSIX - the reader keeps its pages - so this is
    belt and braces rather than a correctness requirement, and `keep=0` is a
    legitimate choice on a filesystem where it is not.
    """
    manifest = _read_manifest(root, group_id)
    if manifest is None:
        return []
    d = scope_dir(root, group_id)
    floor = manifest.generation - keep
    removed = []
    for path in sorted(d.glob("seg-*.eix")):
        try:
            gen = int(path.stem.split("-")[1])
        except (IndexError, ValueError):
            continue
        if gen < floor:
            path.unlink(missing_ok=True)
            removed.append(path.name)
    return removed


def _read_manifest(root: Path, group_id: str) -> Manifest | None:
    try:
        return Manifest.from_json((scope_dir(root, group_id) / MANIFEST_NAME).read_text())
    except FileNotFoundError:
        return None


def _write_manifest(d: Path, manifest: Manifest) -> None:
    """Atomically, for the same reason the segment is: a reader that catches a
    half-written manifest does not get an error, it gets a JSON parse failure
    on what looks like a corrupt index."""
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{MANIFEST_NAME}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(manifest.to_json())
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, d / MANIFEST_NAME)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dir_fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


__all__ = [
    "DEFAULT_MAX_SCAN",
    "EchoIndexError",
    "Hit",
    "Manifest",
    "ScopeIndex",
    "SegmentError",
    "collect",
    "publish",
    "scope_dir",
]
