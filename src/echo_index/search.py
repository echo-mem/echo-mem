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

import fcntl
import hashlib
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Self

import numpy as np

from echo_index.format import (
    FILE_MODE,
    T_OPEN,
    Segment,
    secure_dir,
    write_segment,
)
from echo_segment.errors import SegmentError
from echo_segment.errors import StoreError as EchoIndexError
from echo_segment.layout import durable_fsync

# The point at which a single scope's flat scan stops being negligible against
# a query budget measured in milliseconds. Crossing it is not an error - the
# scan still returns the right answer - but it is a signal that the scope
# wants splitting, so it is surfaced rather than absorbed.
DEFAULT_MAX_SCAN: Final = 200_000

MANIFEST_NAME: Final = "manifest.json"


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
    #: The scope's `graph_epoch` when this segment was projected. None means
    #: the segment predates the field; `matches_source` then returns False,
    #: because an unknown version has to mean "ask the database", never
    #: "assume nothing changed". Same contract as echo_graph's manifest.
    source_version: int | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "group_id": self.group_id,
                "generation": self.generation,
                "segment": self.segment,
                "n": self.n,
                "dim": self.dim,
                "watermark": self.watermark,
                "source_version": self.source_version,
            },
            indent=2,
            sort_keys=True,
        )

    @staticmethod
    def from_json(raw: str) -> Manifest:
        try:
            d = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise EchoIndexError(f"manifest is not valid JSON: {exc}") from exc
        try:
            return Manifest(
                group_id=d["group_id"],
                generation=int(d["generation"]),
                segment=d["segment"],
                n=int(d["n"]),
                dim=int(d["dim"]),
                watermark=int(d["watermark"]),
                # Absent and null both read as None rather than being
                # defaulted, so an older segment fails closed instead of
                # matching some epoch by accident.
                source_version=(
                    None if d.get("source_version") is None
                    else int(d["source_version"])
                ),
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


def _select_top(
    idx: np.ndarray, picked: np.ndarray, edge_ids: np.ndarray, limit: int
) -> np.ndarray:
    """The `limit` best rows, with ties broken by edge id, in O(n).

    The obvious version - `argpartition` by score, then `lexsort` the survivors
    - is wrong, and wrong in the way that is hardest to notice. argpartition
    chooses WHICH of several equally-scoring rows survive the cut, and it makes
    that choice before any tie-break is applied. The lexsort afterwards then
    orders a set that was already the wrong set. Five restatements of one fact
    with `limit=1` returned whichever copy the partition happened to keep, so
    the same scope rebuilt in a different row order answered differently.

    A full sort fixes it and costs nothing at real scope sizes, but it is
    O(n log n): measured at 200,000 rows it is 11.4 ms against 0.8 ms, which
    is the whole query budget at the one size where the scan ceiling says a
    scope is still legal.

    So the cut is done explicitly. Everything strictly better than the
    threshold is in; the remaining slots are filled from the rows tied at it,
    taking the lowest edge ids, which is the documented tie-break. Both steps
    are partitions, so the whole thing stays linear.
    """
    # The threshold is the limit-th largest score.
    cut = np.partition(picked, picked.size - limit)[picked.size - limit]

    better = picked > cut
    chosen = idx[better]
    need = limit - int(better.sum())
    if need <= 0:
        return chosen

    tied = idx[picked == cut]
    if tied.size > need:
        ids = edge_ids[tied]
        tied = tied[np.argpartition(ids, need - 1)[:need]]
    return np.concatenate((chosen, tied))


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
        if segment.n != manifest.n or segment.dim != manifest.dim:
            # Both, not just n. The manifest records dim and nothing checked
            # it, so a segment whose header dim had been corrupted opened
            # cleanly and answered every query against reinterpreted bytes.
            raise EchoIndexError(
                f"manifest says n={manifest.n} dim={manifest.dim}, segment "
                f"holds n={segment.n} dim={segment.dim}. Rebuild this scope."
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

    def matches_source(self, version: int | None) -> bool:
        """Whether this segment was projected from exactly this version.

        True means nothing has changed the scope since the build, so the
        segment IS the answer and no delta query is needed for any `as_of`,
        not merely for ones at or before the watermark.

        A segment with no recorded version returns False. An unknown version
        has to mean "ask the database"; defaulting it to a match would serve
        a stale answer silently, which is the failure this whole layer is
        built to make impossible.
        """
        return (
            self.manifest.source_version is not None
            and version is not None
            and self.manifest.source_version == version
        )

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
        if not np.isfinite(q).all():
            # Every score would be NaN, and NaN compares false against
            # everything, so the "ranking" that came back was whatever order
            # the rows happened to sit in - presented with the same confidence
            # as a real one.
            raise EchoIndexError(
                "query contains NaN or infinity. Scoring it would make every "
                "score NaN and return an arbitrary ordering rather than no "
                "result, so it is refused here instead."
            )

        a = self._segment.arrays

        # One BLAS call over the whole scope. This is the entire search.
        scores = a.vectors @ q

        # Validity, applied to the scores rather than to the vectors: masking
        # first would mean building a compacted copy of the vector block on
        # every query, which costs more than the scan it would shorten.
        #
        # Note that the open case is tested separately rather than folded into
        # the comparison. `t_invalid > as_of` is NOT equivalent to the SQL's
        # `t_invalid IS NULL OR t_invalid > as_of` once NULL is spelled
        # T_OPEN: at `as_of = T_OPEN` the comparison is false for exactly the
        # rows that are open, so every live fact disappeared and the result
        # was an empty list rather than an error. The SQL has two clauses and
        # so does this.
        if as_of is None:
            live = a.t_invalid == T_OPEN
        else:
            live = (a.t_valid <= as_of) & (
                (a.t_invalid == T_OPEN) | (a.t_invalid > as_of)
            )

        if only is not None:
            # int64 explicitly. `np.isin` promotes both sides to a common
            # dtype, so a float64 `only` turned the comparison into one
            # between float64s - and an edge id above 2**53 does not survive
            # that round trip, so ids the caller never passed started
            # matching. `only` is how one scope's read is narrowed to a set of
            # facts, which makes a false match there a cross-fact leak rather
            # than a ranking quirk.
            want = np.ascontiguousarray(only)
            if want.dtype.kind == "f":
                # A float id at or above 2**53 cannot be trusted, and the
                # damage is NOT detectable here: `np.array([2**53 + 1.0])`
                # already holds 2**53, because the literal lost the bit before
                # this function was called. So the test is on magnitude, not
                # on round-tripping - above the boundary we cannot know
                # whether a value is the id the caller meant or its neighbour,
                # and matching the neighbour is a cross-fact leak.
                #
                # Real graphids are around 1.1e15, comfortably below 9.0e15,
                # so this refuses the dangerous range without refusing the
                # dtype a JSON caller actually produces.
                limit_exact = 2.0 ** 53
                if want.size and np.abs(want).max() >= limit_exact:
                    raise EchoIndexError(
                        f"only has dtype {want.dtype} and contains a value at "
                        f"or above 2**53. Edge ids are int64 and float64 "
                        "cannot represent every integer that large, so a value "
                        "here may already be its neighbour rather than the id "
                        "meant. Pass int64."
                    )
            as_int = want.astype(np.int64)
            if not np.array_equal(as_int.astype(want.dtype), want):
                raise EchoIndexError(
                    f"only has dtype {want.dtype} and does not convert to "
                    "int64 exactly. Edge ids are int64; comparing them as "
                    "floats silently matches ids that were never passed."
                )
            live &= np.isin(a.edge_ids, as_int)

        if floor is not None:
            live &= scores >= np.float32(floor)

        idx = np.flatnonzero(live)
        if idx.size == 0:
            return []

        picked = scores[idx]
        if idx.size > limit:
            idx = _select_top(idx, picked, a.edge_ids, limit)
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
    source_version: int | None = None,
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
    vectors = np.ascontiguousarray(vectors, dtype=np.float32)
    if vectors.ndim != 2:
        raise EchoIndexError(
            f"vectors is {vectors.ndim}-dimensional, expected [n, dim]. A 1-D "
            "block is a single vector that forgot its outer list; publishing "
            "it used to raise IndexError from shape[1], which names numpy's "
            "problem rather than the caller's."
        )
    n, dim = int(vectors.shape[0]), int(vectors.shape[1])

    if n and not np.isfinite(vectors).all():
        # Checked before the norm test below, which would otherwise report
        # "L2 norm nan" - true, but it names the symptom and sends the reader
        # looking at normalisation instead of at the embedder.
        bad = int(np.argmax(~np.isfinite(vectors).all(axis=1)))
        raise SegmentError(
            f"row {bad} contains NaN or infinity; refused before it can be "
            "stored. A non-finite value makes that row's score NaN, and NaN "
            "compares false against everything, so the row is neither ranked "
            "nor excluded - it displaces a real answer silently."
        )

    if n:
        norms = np.linalg.norm(vectors, axis=1)
        if not np.allclose(norms, 1.0, atol=1e-3):
            worst = int(np.argmax(np.abs(norms - 1.0)))
            raise EchoIndexError(
                f"row {worst} has L2 norm {norms[worst]:.4f}, not 1. `Hit.score` "
                "is documented as a cosine similarity that means the same thing "
                "from one query to the next, and callers threshold on it. Over "
                "unnormalised rows it is a dot product wearing that name, so "
                "the claim is refused here rather than quietly broken. "
                "`build.build_scope` normalises; a direct caller must too."
            )

    d = secure_dir(scope_dir(root, group_id))

    # Publishing is read-modify-write on the generation counter, and two
    # processes doing it concurrently both read the same current generation,
    # both write `seg-NNNNNN.eix` under the same name, and the second manifest
    # wins - so one caller's segment is silently discarded and neither is
    # told. Eight concurrent publishers lost most of them.
    #
    # A whole-scope exclusive lock is the right granularity because that is
    # exactly the unit a generation covers. It is advisory and process-local
    # to this directory, which is enough: segments are machine-local derived
    # data, and the hosted service runs one replica.
    with publish_lock(d):
        current = _read_manifest(root, group_id)
        generation = (current.generation + 1) if current else 1
        if current is not None and current.dim != dim and current.n:
            raise EchoIndexError(
                f"scope {group_id!r} is {current.dim}-dimensional and this "
                f"generation is {dim}. Changing dimension means re-embedding "
                "the scope, which is a rebuild of everything rather than a "
                "new generation of the same thing."
            )
        name = f"seg-{generation:06d}.eix"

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
            source_version=source_version,
        )
        write_manifest_atomically(d, MANIFEST_NAME, manifest.to_json())
    return manifest


@contextmanager
def publish_lock(d: Path) -> Iterator[None]:
    """An exclusive lock over one scope's directory, held for a publish.

    A separate lock file rather than a lock on the manifest: the manifest is
    replaced by rename, so a descriptor held on it refers to the old inode the
    moment anybody publishes, and the lock stops excluding anything.

    Public because Echo Graph publishes into the same scope directory and
    needs the same exclusion. One lock file covers both, which serialises a
    graph publish against a vector publish for a scope - harmless, since both
    are rebuilds of the same scope's derived data.
    """
    path = d / ".publish.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR, FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def collect(root: Path, group_id: str, *, keep: int = 1) -> list[str]:
    """Remove segments older than the current generation.

    `keep` generations behind the current one are left alone, because a reader
    that opened just before a publish is still mapping one of them. Unlinking
    a mapped file is safe on POSIX - the reader keeps its pages - so this is
    belt and braces rather than a correctness requirement, and `keep=0` is a
    legitimate choice on a filesystem where it is not.
    """
    if keep < 0:
        raise EchoIndexError(
            f"keep={keep}. A negative keep puts the collection floor ABOVE the "
            "current generation, so the live segment is deleted and the "
            "manifest is left naming a file that is gone."
        )
    manifest = _read_manifest(root, group_id)
    if manifest is None:
        return []
    return collect_generations(
        scope_dir(root, group_id), "seg-*.eix", manifest.generation - keep
    )


def collect_generations(d: Path, pattern: str, floor: int) -> list[str]:
    """Unlink every `<prefix>-NNNNNN.<ext>` in `d` below `floor`.

    Shared with Echo Graph, whose segments live in the same scope directory
    under a different name. A file whose generation cannot be parsed is left
    alone rather than removed: this walks a directory the user can see, and a
    collector that deletes what it does not recognise is one bad glob away
    from removing something it was never pointed at.
    """
    removed = []
    for path in sorted(d.glob(pattern)):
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


def write_manifest_atomically(d: Path, name: str, body: str) -> None:
    """Atomically, for the same reason the segment is: a reader that catches a
    half-written manifest does not get an error, it gets a JSON parse failure
    on what looks like a corrupt index.

    Takes the name and the body rather than a `Manifest` so Echo Graph's
    manifest, which has different fields, goes through the same durability
    path instead of a second copy of it."""
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{name}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
            fh.flush()
            durable_fsync(fh.fileno())
        os.replace(tmp, d / name)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dir_fd = os.open(d, os.O_RDONLY)
    try:
        durable_fsync(dir_fd)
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
