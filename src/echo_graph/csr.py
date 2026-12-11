"""Echo Graph: the scoped, exact adjacency structure.

What this replaces, and what it does not
----------------------------------------
Postgres stays the system of record. `graph_node` and `graph_edge` (migration
0039) hold the truth and take writes transactionally, and this is a DERIVED
read structure rebuilt from them, exactly as an Echo Index segment is derived
from `fact_embedding`. That is what keeps `erasure.erase()`, `inbox.drain()`
and `write_episode()` atomic across both halves: atomicity stays Postgres's
job and this only accelerates reads. A bug here costs a rebuild, never data.

Why a CSR rather than an index on the edge table
------------------------------------------------
Because the engine already does variable-length traversal, and it does it one
round trip per hop. `causality._walk` runs up to `MAX_HOPS = 6` separate
`_causal_step` queries, each of which re-reads the edge table, re-applies the
bitemporal predicate over the whole scope's candidate set, and re-sorts. The
audit of every graph operation in the engine found three such multi-hop
readers - `causality._walk`, `authored.candidates` (a fixed two hops in one
statement) and `query_memory._graph_candidates` (depth one, same shape) - and
all three start from a bounded seed set inside one scope.

A compressed sparse row over one scope answers a hop by slicing one array.
There is no plan, no join, no predicate the index cannot see, and no round
trip. The migration note for 0039 records the measurement that motivates all
of this: `claims_of` plans as a sequential scan through Cypher at 3.75 ms and
as an index-only scan against the table at 0.026 ms. Same data, same
question, 144x. This takes the same argument one step further for the reads
that are shaped like traversal rather than like lookup.

Layout
------
Dense local indices throughout. Nodes are numbered 0..n_nodes-1 in ascending
external id order, edges 0..n_edges-1 in ascending external id order. The
second of those is load-bearing and not merely tidy: roughly a dozen
statements in the engine end `ORDER BY e.id`, described in their own comments
as "arbitrary but FIXED" so that a rerun of an eval scores the same thing
twice. Numbering edges in id order makes that ordering free - a set of local
edge indices sorted ascending is already sorted by external id.

    node_ids   int64[n_nodes]      external node id, ascending
    indptr     int64[n_nodes+1]    CSR row offsets into the incidence arrays
    indices    int32[2*n_edges]    the OTHER endpoint, as a local node index
    inc_edge   int32[2*n_edges]    which edge this incidence slot came from
    edge_ids   int64[n_edges]      external edge id, ascending
    src        int32[n_edges]      local node index of start_id
    dst        int32[n_edges]      local node index of end_id
    t_valid    int64[n_edges]
    t_invalid  int64[n_edges]      T_OPEN for "still valid", never NULL
    hint       int8[n_edges]       causal_hint, as a code; see HINT_CODES
    conf       float32[n_edges]

Every edge occupies a slot at BOTH endpoints, which is the "undirected
incidence" the audit asks for: around a dozen statements read
`start_id = ANY(...) OR end_id = ANY(...)`, and a structure that only indexed
one direction would answer half of each of them. Direction is still stored,
in `src` and `dst`, because callers project start and end and because the
orientation-aware causal hop needs to know which end it is standing on.

There is deliberately no `nnz` field in the header. It is exactly 2*n_edges,
so deriving it means a corrupt or forged header cannot desynchronise the
incidence arrays from the payload arrays - it can only describe a file of the
wrong length, which `map_sections` refuses.

What is NOT in here
-------------------
The edge's text. `fact`, `provenance`, `agent_id`, `project` and
`relation_type` stay in Postgres and are hydrated by `_fetch_facts`, the same
way an Echo Index hit is a bare `(edge_id, score)`. This structure answers
WHICH edges, which is the question traversal asks; answering WHAT they say
from a memory map would mean either a variable-length blob section or a
fixed-width truncation of free text, and the first is a second storage engine
while the second loses data.

`relation_type` is absent for the same reason plus one more: the identity key
it serves, `(group_id, start, end, relation_type)` on the live subset, is a
WRITE-path question (`write_episode._find_active_edge`), and 0039 answers it
with a partial unique index that also makes a second live edge for the same
relation impossible to insert. A derived read structure is the wrong place to
re-answer it.
"""

from __future__ import annotations

import json
import struct
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Self

import numpy as np

from echo_index.format import (
    ALIGN,
    BOM,
    HEADER_BYTES,
    T_OPEN,
    Section,
    map_sections,
    read_header,
    secure_dir,
    write_sections,
)
from echo_index.search import (
    collect_generations,
    publish_lock,
    scope_dir,
    write_manifest_atomically,
)
from echo_segment.errors import SegmentError
from echo_segment.errors import StoreError as EchoIndexError

# "ECHOGR" then a format version, parallel to the index's "ECHOIX". A reader
# that does not recognise the version refuses rather than guessing, because
# everything after the header is raw bytes and a wrong guess reads as
# plausible integers - an indptr from one generation indexing an indices from
# another is a traversal into whatever happens to be at that offset.
MAGIC: Final = b"ECHOGR\x01\x00"
FORMAT_VERSION: Final = 1

GRAPH_MANIFEST_NAME: Final = "graph.json"
SEGMENT_GLOB: Final = "graph-*.egr"

# magic, version, reserved, n_nodes, n_edges, byte-order mark, padding to 64.
#
# `BOM` is imported rather than defined here. It was defined twice, once in
# each format, which is two constants that can disagree about endianness while
# every test passes - the exact failure the shared layout exists to prevent.
_HEADER_STRUCT: Final = struct.Struct("<8sIIQQQ24x")

# Local indices are int32 on disk. A scope with two billion nodes is not a
# scope, it is a tenancy design problem - the index's own scan ceiling calls
# a single scope of 200,000 vectors the point at which splitting is the
# answer. The limit is checked at build time so it arrives as a refusal with
# a reason rather than as a silent wraparound into negative indices.
MAX_LOCAL: Final = 2**31 - 1

# causal_hint as a fixed-width code, because an int8 is the only thing that
# belongs in a positional array beside the other per-edge payloads.
#
# The code for NULL is 0 and nothing else is 0, so "has a hint" is `!= 0` -
# the exact shape of the SQL's `causal_hint IS NOT NULL`, which is what
# `authored.AUTHORED` tests and what `_causal_step` requires. The vocabulary
# is `write_episode.VALID_CAUSAL_HINTS`, and a hint outside it is refused at
# build time rather than folded into an "other" code: folding would make a
# traversal return a hint string the store does not contain.
HINT_NONE: Final = 0
HINT_CODES: Final = {
    "caused_by": 1,
    "led_to": 2,
    "enabled_by": 3,
    "blocked_by": 4,
    "contradicts": 5,
}
HINT_NAMES: Final = {code: name for name, code in HINT_CODES.items()}

# Which end of an edge is the cause, as codes. This mirrors
# `write_episode.CAUSE_IS_SOURCE = {"led_to"}`, and the mirror is checked by a
# test rather than by an import: this package sits under the storage layer and
# importing the ingestion path from it would invert the dependency. The test
# compares both sets, so adding a hint upstream fails here instead of silently
# orienting the new hint as cause-is-target.
CAUSE_IS_SOURCE_CODES: Final = frozenset({HINT_CODES["led_to"]})

# `contradicts` is symmetric and carries no direction, so `_causal_step`
# excludes it from the walk and reports it separately. Named rather than
# spelled as 5 at three call sites.
HINT_CONTRADICTS: Final = HINT_CODES["contradicts"]


class GraphBuildError(EchoIndexError):
    """A scope could not be projected into a CSR."""


@dataclass(frozen=True, slots=True)
class GraphManifest:
    """What generation a scope's graph is currently on.

    `watermark` means what it means for a vector segment: the moment the
    structure was built, in the same second granularity the edges use.
    Anything written after it is not in here.

    The consequence differs, though, and it is the reason `fresh_as_of` is a
    method on the reader rather than a comment. A ranking can be patched row
    by row - Echo Index unions in the additions and subtracts the retractions,
    and the answer is exact. A traversal cannot: one edge added after the
    watermark can connect two components, so a chain that does not exist in
    the segment exists in Postgres and no amount of post-filtering invents it.
    A stale graph is therefore answered by rebuilding it or by falling back,
    never by patching, and `delta` exists to say which.
    """

    group_id: str
    generation: int
    segment: str
    n_nodes: int
    n_edges: int
    watermark: int
    #: An opaque version of the SOURCE this CSR was projected from, supplied
    #: by the caller and never interpreted here. A caller that can answer
    #: "has the source changed since this was built" exactly - a row counter,
    #: a transaction id, a content hash - should pass it, because `watermark`
    #: cannot answer that question for a traversal.
    #:
    #: `watermark` is a moment, and a reader asking about NOW is always after
    #: it. That is correct for a ranking, which patches the difference, and
    #: useless for a traversal, which cannot: one edge added since the build
    #: can join two components and create a path no post-filter invents, so
    #: the reader has to refuse rather than patch, and a moment-based test
    #: refuses every current-time read forever.
    #:
    #: None means the segment predates this field. `matches_source` then
    #: returns False, because an unknown version has to mean "rebuild".
    source_version: int | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "group_id": self.group_id,
                "generation": self.generation,
                "segment": self.segment,
                "n_nodes": self.n_nodes,
                "n_edges": self.n_edges,
                "watermark": self.watermark,
                "source_version": self.source_version,
            },
            indent=2,
            sort_keys=True,
        )

    @staticmethod
    def from_json(raw: str) -> GraphManifest:
        try:
            d = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise EchoIndexError(f"graph manifest is not valid JSON: {exc}") from exc
        try:
            return GraphManifest(
                group_id=d["group_id"],
                generation=int(d["generation"]),
                segment=d["segment"],
                n_nodes=int(d["n_nodes"]),
                n_edges=int(d["n_edges"]),
                watermark=int(d["watermark"]),
                # Absent in a segment written before this field existed. Read
                # as None rather than defaulted to anything, so the reader
                # fails closed instead of matching by accident.
                source_version=(
                    None if d.get("source_version") is None else int(d["source_version"])
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise EchoIndexError(f"unreadable graph manifest: {exc}") from exc


def graph_sections(n_nodes: int, n_edges: int) -> list[Section]:
    """Echo Graph's arrays, in file order.

    `nnz` is 2*n_edges by construction - one slot per endpoint per edge,
    including both slots of a self-loop.
    """
    nnz = 2 * n_edges
    return [
        ("node_ids", np.int64, (n_nodes,)),
        ("indptr", np.int64, (n_nodes + 1,)),
        ("indices", np.int32, (nnz,)),
        ("inc_edge", np.int32, (nnz,)),
        ("edge_ids", np.int64, (n_edges,)),
        ("src", np.int32, (n_edges,)),
        ("dst", np.int32, (n_edges,)),
        ("t_valid", np.int64, (n_edges,)),
        ("t_invalid", np.int64, (n_edges,)),
        ("hint", np.int8, (n_edges,)),
        ("conf", np.float32, (n_edges,)),
    ]


def build_csr(
    node_ids: np.ndarray, src: np.ndarray, dst: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """`indptr`, `indices` and `inc_edge` for one scope.

    Takes local endpoint indices and returns the incidence arrays, with each
    node's slots ordered by ASCENDING EDGE INDEX - which, because edges are
    numbered in external id order, is ascending external edge id. That is the
    ordering `_causal_step` gets from `ORDER BY e.id` and the one a dozen
    other statements call arbitrary and fixed, so producing it here means no
    caller has to sort to reproduce it.

    `np.lexsort` and not a stable `argsort`: the slots arrive as every start
    followed by every end, so a stable sort keyed on the node alone groups
    correctly and then orders starts-before-ends within a node, which is
    neither edge id order nor any other order a reader could name. The
    secondary key is the edge index.
    """
    n_nodes = int(node_ids.shape[0])
    n_edges = int(src.shape[0])

    # Checked here as well as in `_check_structure`, because this runs first
    # and numpy gets there before the check does: a negative endpoint reaches
    # `np.bincount` and comes back as "'list' argument must have no negative
    # elements", which names numpy's problem rather than the caller's. An
    # endpoint out of range is a builder that resolved a node id wrongly, and
    # that is what the message should say.
    for name, arr in (("src", src), ("dst", dst)):
        if arr.size and (int(arr.min()) < 0 or int(arr.max()) >= n_nodes):
            raise SegmentError(
                f"{name} holds a local index outside 0..{n_nodes - 1}. Fancy "
                "indexing with a negative one wraps to the end of the array "
                "rather than raising."
            )

    ends = np.concatenate((src, dst)).astype(np.int64, copy=False)
    owner = np.concatenate(
        (np.arange(n_edges, dtype=np.int64), np.arange(n_edges, dtype=np.int64))
    )
    other = np.concatenate((dst, src)).astype(np.int64, copy=False)

    order = np.lexsort((owner, ends))
    indptr = np.zeros(n_nodes + 1, dtype=np.int64)
    np.cumsum(np.bincount(ends, minlength=n_nodes), out=indptr[1:])
    return (
        indptr,
        np.ascontiguousarray(other[order], dtype=np.int32),
        np.ascontiguousarray(owner[order], dtype=np.int32),
    )


def write_graph_segment(
    path: Path,
    *,
    node_ids: np.ndarray,
    indptr: np.ndarray,
    indices: np.ndarray,
    inc_edge: np.ndarray,
    edge_ids: np.ndarray,
    src: np.ndarray,
    dst: np.ndarray,
    t_valid: np.ndarray,
    t_invalid: np.ndarray,
    hint: np.ndarray,
    conf: np.ndarray,
) -> None:
    """Write one Echo Graph segment, atomically.

    The atomicity, the dtype and shape checks and the layout come from
    `write_sections`, shared with Echo Index. What is checked here is what is
    specific to a CSR, and all of it is checked on the WRITE side on purpose:
    a structurally broken CSR does not fail when it is read, it indexes
    somewhere else and returns a neighbour that is not one.
    """
    n_nodes = int(node_ids.shape[0])
    n_edges = int(edge_ids.shape[0])
    if n_nodes > MAX_LOCAL or n_edges > MAX_LOCAL:
        raise GraphBuildError(
            f"scope has {n_nodes} nodes and {n_edges} edges; local indices are "
            f"int32 and stop being representable at {MAX_LOCAL}."
        )
    _check_structure(
        n_nodes=n_nodes,
        n_edges=n_edges,
        node_ids=node_ids,
        indptr=indptr,
        indices=indices,
        inc_edge=inc_edge,
        edge_ids=edge_ids,
        src=src,
        dst=dst,
    )
    write_sections(
        path,
        header=_HEADER_STRUCT.pack(
            MAGIC, FORMAT_VERSION, 0, n_nodes, n_edges, BOM
        ),
        sections=graph_sections(n_nodes, n_edges),
        arrays={
            "node_ids": node_ids,
            "indptr": indptr,
            "indices": indices,
            "inc_edge": inc_edge,
            "edge_ids": edge_ids,
            "src": src,
            "dst": dst,
            "t_valid": t_valid,
            "t_invalid": t_invalid,
            "hint": hint,
            "conf": conf,
        },
    )


def _check_structure(
    *,
    n_nodes: int,
    n_edges: int,
    node_ids: np.ndarray,
    indptr: np.ndarray,
    indices: np.ndarray,
    inc_edge: np.ndarray,
    edge_ids: np.ndarray,
    src: np.ndarray,
    dst: np.ndarray,
) -> None:
    """Everything about a CSR that is cheap to check and silent when wrong.

    Run at write time and again at open time. The open-time cost is one pass
    over arrays that are about to be read anyway - at the index's own 200,000
    ceiling that is a few hundred microseconds against a query budget measured
    in milliseconds - and the failure it prevents is the one the vector layer's
    adversarial pass kept finding: not a crash, a confident answer computed
    over the wrong bytes.
    """
    nnz = 2 * n_edges
    if int(indptr.shape[0]) != n_nodes + 1:
        raise SegmentError(
            f"indptr has {indptr.shape[0]} entries, a CSR over {n_nodes} nodes "
            f"needs {n_nodes + 1}"
        )
    if int(indptr[0]) != 0 or int(indptr[-1]) != nnz:
        raise SegmentError(
            f"indptr runs {int(indptr[0])}..{int(indptr[-1])}, a CSR over "
            f"{n_edges} edges runs 0..{nnz}. Every edge occupies a slot at "
            "both endpoints, so a total that is not twice the edge count means "
            "one of the two arrays is from a different generation."
        )
    if n_nodes and np.any(np.diff(indptr) < 0):
        raise SegmentError(
            "indptr is not non-decreasing; a row would have negative length "
            "and slice backwards into the preceding node's neighbours."
        )
    if n_nodes > 1 and np.any(np.diff(node_ids) <= 0):
        raise SegmentError(
            "node_ids is not strictly ascending. Local indices are found by "
            "binary search, which does not fail on an unsorted array - it "
            "returns the wrong node."
        )
    if n_edges > 1 and np.any(np.diff(edge_ids) <= 0):
        raise SegmentError(
            "edge_ids is not strictly ascending. Besides the binary search, "
            "ascending ids are what makes a set of local edge indices sorted "
            "ascending equal to `ORDER BY e.id`."
        )
    for name, arr, ceiling in (
        ("indices", indices, n_nodes),
        ("inc_edge", inc_edge, n_edges),
        ("src", src, n_nodes),
        ("dst", dst, n_nodes),
    ):
        if arr.size and (int(arr.min()) < 0 or int(arr.max()) >= ceiling):
            raise SegmentError(
                f"{name} holds a local index outside 0..{ceiling - 1}. Fancy "
                "indexing with a negative one wraps to the end of the array "
                "rather than raising."
            )
    if inc_edge.size != nnz or indices.size != nnz:
        raise SegmentError(
            f"incidence arrays hold {indices.size}/{inc_edge.size} slots, "
            f"{nnz} expected"
        )


class GraphSegment:
    """One scope's CSR, memory-mapped.

    Opening reads 64 bytes of header, maps the file, and checks the structure
    - see `_check_structure` for why that last part is not deferred.
    """

    __slots__ = ("_mm", "_path", "arrays")

    def __init__(self, path: Path) -> None:
        self._path = path
        magic, version, _reserved, n_nodes, n_edges, bom = read_header(
            path, _HEADER_STRUCT
        )
        if magic != MAGIC:
            raise SegmentError(f"{path} is not an Echo Graph segment (magic {magic!r})")
        if version != FORMAT_VERSION:
            raise SegmentError(
                f"{path} is format version {version}, this build reads "
                f"{FORMAT_VERSION}. Rebuild the segment; it is derived data."
            )
        if bom != BOM:
            raise SegmentError(
                f"{path} was written with a different byte order. Segments are "
                "native-endian and machine-local by design. Rebuild it here."
            )
        self._mm, self.arrays = map_sections(path, graph_sections(n_nodes, n_edges))
        _check_structure(
            n_nodes=n_nodes,
            n_edges=n_edges,
            node_ids=self.arrays["node_ids"],
            indptr=self.arrays["indptr"],
            indices=self.arrays["indices"],
            inc_edge=self.arrays["inc_edge"],
            edge_ids=self.arrays["edge_ids"],
            src=self.arrays["src"],
            dst=self.arrays["dst"],
        )

    @property
    def path(self) -> Path:
        return self._path

    @property
    def n_nodes(self) -> int:
        return int(self.arrays["node_ids"].shape[0])

    @property
    def n_edges(self) -> int:
        return int(self.arrays["edge_ids"].shape[0])

    def close(self) -> None:
        """Drop the references, do NOT call `mmap.close()`.

        The reasoning is `Segment.close`'s, and it is worth repeating because
        the consequence is a segfault with no traceback: unmapping while a
        numpy view into the mapping is still alive does not raise, it takes
        the process down the next time anything touches that view.
        """
        self._mm = None  # type: ignore[assignment]
        self.arrays = None  # type: ignore[assignment]

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class ScopeGraph:
    """One scope's graph, opened for reading.

    Every public method takes and returns EXTERNAL ids - the same `node_id`
    and `fact_id` integers the rest of the engine and its callers hold - and
    keeps dense local indices inside. Callers already hold external ids and
    nothing outside this module has a reason to learn a second numbering;
    `local_node`/`local_edge` are available for code that wants to stay in
    index space across several calls.

    An id this scope does not hold is dropped rather than refused, because
    that is what the SQL does: a seed id from another scope simply produces no
    row. The one place that is NOT the right behaviour is tenancy, and the
    structure handles it differently - a per-scope CSR cannot return another
    scope's edge, so `across.py`'s ScopeViolation check becomes impossible to
    fail rather than checked.
    """

    __slots__ = ("_seg", "manifest")

    def __init__(self, manifest: GraphManifest, segment: GraphSegment) -> None:
        self.manifest = manifest
        self._seg = segment

    @classmethod
    def open(cls, root: Path, group_id: str) -> ScopeGraph | None:
        """The current generation, or None if this scope has no graph.

        None is not an error, for the reason `ScopeIndex.open` gives: a scope
        between its first write and its first build is in a normal state and
        the caller's correct response is the SQL path.
        """
        d = scope_dir(root, group_id)
        try:
            manifest = GraphManifest.from_json((d / GRAPH_MANIFEST_NAME).read_text())
        except FileNotFoundError:
            return None
        spath = d / manifest.segment
        try:
            segment = GraphSegment(spath)
        except FileNotFoundError as exc:
            raise EchoIndexError(
                f"graph manifest for {group_id!r} names {manifest.segment}, "
                "which is missing. The index is derived; rebuild this scope."
            ) from exc
        if segment.n_nodes != manifest.n_nodes or segment.n_edges != manifest.n_edges:
            raise EchoIndexError(
                f"graph manifest says n_nodes={manifest.n_nodes} "
                f"n_edges={manifest.n_edges}, segment holds "
                f"n_nodes={segment.n_nodes} n_edges={segment.n_edges}. "
                "Rebuild this scope."
            )
        return cls(manifest, segment)

    # ---- shape -----------------------------------------------------------

    @property
    def n_nodes(self) -> int:
        return self._seg.n_nodes

    @property
    def n_edges(self) -> int:
        return self._seg.n_edges

    @property
    def watermark(self) -> int:
        return self.manifest.watermark

    @property
    def node_ids(self) -> np.ndarray:
        """External node ids, ascending, positionally aligned with local
        indices."""
        return self._seg.arrays["node_ids"]

    @property
    def edge_ids(self) -> np.ndarray:
        """External edge ids, ascending, positionally aligned with every
        per-edge payload array. This is the stable external edge id audit §7.6
        asks for: it is `graph_edge.edge_id`, which 0039 preserved exactly
        from the graphid, and repointing an endpoint is an UPDATE to `src`/
        `dst` that does not move it."""
        return self._seg.arrays["edge_ids"]

    @property
    def hints(self) -> np.ndarray:
        """Per-edge `causal_hint`, as codes. See HINT_CODES."""
        return self._seg.arrays["hint"]

    @property
    def conf(self) -> np.ndarray:
        """Per-edge confidence as the ordinal weight `build.CONFIDENCE_WEIGHT`
        defines. Carried rather than used: it is what a future weighted
        traversal needs `-log(conf)` from, and adding it later would be a
        format change for four bytes an edge."""
        return self._seg.arrays["conf"]

    def fresh_as_of(self, moment: int) -> bool:
        """Whether this structure is exact for a read about `moment`.

        True means no delta is needed and the answer is complete. False means
        Postgres may hold an edge this structure does not, and - unlike a
        ranking - a traversal cannot be patched after the fact, because an
        edge added since the build can create a path rather than merely
        reorder one. The honest responses are to rebuild or to fall back.
        """
        return moment <= self.manifest.watermark

    def matches_source(self, version: int) -> bool:
        """Whether the source is still exactly what this was projected from.

        True means nothing has changed since the build, so the structure is
        exact for ANY moment, including now - which `fresh_as_of` can never
        say, because a moment-based test is always behind the clock.

        False when the versions differ, and False when this segment carries
        no version at all. The second case is a segment written before the
        field existed, and treating an unknown version as a match is how a
        stale graph starts answering.
        """
        return (
            self.manifest.source_version is not None
            and self.manifest.source_version == version
        )

    # ---- identity --------------------------------------------------------

    def local_node(self, node_id: int) -> int | None:
        """The local index of an external node id, or None."""
        found = self._lookup(self.node_ids, np.asarray([node_id], dtype=np.int64))
        return None if found.size == 0 else int(found[0])

    def local_edge(self, edge_id: int) -> int | None:
        found = self._lookup(self.edge_ids, np.asarray([edge_id], dtype=np.int64))
        return None if found.size == 0 else int(found[0])

    def local_nodes(self, node_ids: Iterable[int]) -> np.ndarray:
        """Local indices for these external node ids, ids this scope does not
        hold dropped, in the order given."""
        return self._lookup(self.node_ids, _as_ids(node_ids))

    def local_edges(self, edge_ids: Iterable[int]) -> np.ndarray:
        return self._lookup(self.edge_ids, _as_ids(edge_ids))

    @staticmethod
    def _lookup(sorted_ids: np.ndarray, wanted: np.ndarray) -> np.ndarray:
        """Binary search, with the hit confirmed.

        `np.searchsorted` returns an INSERTION POINT, not a match: an id this
        scope does not hold comes back as the position where it would go,
        which is a perfectly valid local index belonging to a different node.
        Taking that position without comparing is how a lookup for a foreign
        id returns somebody else's neighbours.
        """
        if wanted.size == 0 or sorted_ids.size == 0:
            return np.empty(0, dtype=np.int64)
        pos = np.searchsorted(sorted_ids, wanted)
        pos = np.clip(pos, 0, sorted_ids.size - 1)
        return pos[sorted_ids[pos] == wanted].astype(np.int64, copy=False)

    # ---- bitemporal validity --------------------------------------------

    def live(self, as_of: int | None = None, *, temporal: bool = True) -> np.ndarray:
        """The boolean mask of edges valid at `as_of`.

        One function, used by every traversal and by `degree`, because the
        audit asks for the predicate at traversal time AND at degree time and
        two copies of a bitemporal predicate is how they stop agreeing.

        The open case is tested SEPARATELY rather than folded into the
        comparison. `t_invalid > as_of` is not equivalent to the SQL's
        `t_invalid IS NULL OR t_invalid > as_of` once NULL is spelled T_OPEN:
        at `as_of = T_OPEN` the comparison is false for exactly the rows that
        are open, so every live edge vanishes and the traversal returns an
        empty chain rather than an error. Echo Index shipped that bug; the SQL
        has two clauses and so does this.

        `temporal=False` drops the time filter entirely, which is NOT the same
        as a very late `as_of` and is needed by exactly one caller shape:
        `erasure._incident_edges` and `erasure._orphans` consider every
        version of every edge, live or superseded, because a superseded edge
        is still a row that pins its node against deletion. Passing an `as_of`
        with it is refused rather than ignored.
        """
        a = self._seg.arrays
        if not temporal:
            if as_of is not None:
                raise EchoIndexError(
                    "temporal=False with an as_of is a contradiction: one asks "
                    "for every version and the other for the versions valid at "
                    "an instant. Refused rather than silently preferring one."
                )
            return np.ones(self.n_edges, dtype=bool)
        if as_of is None:
            return a["t_invalid"] == T_OPEN
        return (a["t_valid"] <= as_of) & (
            (a["t_invalid"] == T_OPEN) | (a["t_invalid"] > as_of)
        )

    # ---- incidence -------------------------------------------------------

    def _slots(self, local_nodes: np.ndarray) -> np.ndarray:
        """The incidence slots belonging to these local nodes.

        A loop over a bounded frontier rather than a vectorised gather. Every
        caller's frontier is small - seeds, anchors, one BFS level - and the
        vectorised form (repeat/cumsum into a ragged range) is four lines
        nobody can check against the SQL it reproduces. `causality.py` makes
        the same trade one level up and says why: "the version a person can
        read is the version that stays correct".
        """
        if local_nodes.size == 0:
            return np.empty(0, dtype=np.int64)
        indptr = self._seg.arrays["indptr"]
        return np.concatenate(
            [np.arange(indptr[i], indptr[i + 1], dtype=np.int64) for i in local_nodes]
        )

    def incident_local(
        self,
        local_nodes: np.ndarray,
        *,
        as_of: int | None = None,
        temporal: bool = True,
        exclude: np.ndarray | None = None,
    ) -> np.ndarray:
        """Local edge indices touching any of these nodes, ascending, once each.

        Deduplicated, which matters in two cases the SQL handles for free and
        a naive CSR walk gets wrong: an edge whose two endpoints are both in
        the frontier occupies a slot under each, and a self-loop occupies two
        slots under the one node. `start_id = ANY(...) OR end_id = ANY(...)`
        returns such a row once, and so does this.

        `np.unique` sorts, and local indices ascend with external edge id, so
        the result is already in `ORDER BY e.id`.
        """
        slots = self._slots(local_nodes)
        if slots.size == 0:
            return np.empty(0, dtype=np.int64)
        edges = self._seg.arrays["inc_edge"][slots].astype(np.int64, copy=False)
        keep = self.live(as_of, temporal=temporal)[edges]
        if exclude is not None and exclude.size:
            keep &= ~np.isin(edges, exclude)
        return np.unique(edges[keep])

    def incident_edges(
        self,
        node_ids: Iterable[int],
        *,
        as_of: int | None = None,
        temporal: bool = True,
        exclude: Iterable[int] | None = None,
    ) -> list[int]:
        """External edge ids touching any of these nodes, ascending."""
        excluded = None if exclude is None else self.local_edges(exclude)
        local = self.incident_local(
            self.local_nodes(node_ids),
            as_of=as_of,
            temporal=temporal,
            exclude=excluded,
        )
        return [int(e) for e in self.edge_ids[local]]

    def neighbours(
        self, node_ids: Iterable[int], *, as_of: int | None = None
    ) -> list[int]:
        """The external ids of nodes one undirected hop away, ascending.

        `ingestion/neighbourhood.py:145` asks exactly this as a UNION of two
        scoped selects. Here it is the `indices` array, which is what a CSR's
        `indices` is for.
        """
        local = self.local_nodes(node_ids)
        slots = self._slots(local)
        if slots.size == 0:
            return []
        a = self._seg.arrays
        edges = a["inc_edge"][slots].astype(np.int64, copy=False)
        keep = self.live(as_of)[edges]
        return [int(n) for n in np.unique(self.node_ids[a["indices"][slots][keep]])]

    # ---- degree ----------------------------------------------------------

    def degree(
        self,
        node_ids: Iterable[int] | None = None,
        *,
        as_of: int | None = None,
        temporal: bool = True,
        exclude: Iterable[int] | None = None,
    ) -> np.ndarray:
        """Endpoint count per node over the selected subset of edges.

        With `node_ids=None` this is the whole scope, aligned with
        `self.node_ids`; otherwise it is aligned with the ids given, and an id
        this scope does not hold scores 0.

        Counted as ENDPOINT SLOTS, not distinct edges, because that is what
        `scratchpad.py`'s centrality counts: its `degree` CTE is a `count(*)`
        over `SELECT start_id ... UNION ALL SELECT end_id ...`, so a self-loop
        contributes two. Matching the arithmetic matters more than it looks -
        centrality is the scratchpad's primary sort key, and an off-by-one on
        one node reorders the whole page.
        """
        a = self._seg.arrays
        keep = self.live(as_of, temporal=temporal)
        if exclude is not None:
            dropped = self.local_edges(exclude)
            if dropped.size:
                keep = keep.copy()
                keep[dropped] = False
        counts = np.bincount(
            a["src"][keep].astype(np.int64, copy=False), minlength=self.n_nodes
        ) + np.bincount(
            a["dst"][keep].astype(np.int64, copy=False), minlength=self.n_nodes
        )
        if node_ids is None:
            return counts
        wanted = _as_ids(node_ids)
        out = np.zeros(wanted.size, dtype=counts.dtype)
        pos = np.searchsorted(self.node_ids, wanted)
        pos = np.clip(pos, 0, max(self.n_nodes - 1, 0))
        if self.n_nodes:
            hit = self.node_ids[pos] == wanted
            out[hit] = counts[pos[hit]]
        return out

    def orphans(self, node_ids: Iterable[int], *, erased: Iterable[int]) -> list[int]:
        """Of these nodes, the ones left with no edge at all once `erased` goes.

        Degree-after-deletion, `erasure._orphans`. Two things about it are
        easy to get wrong and both are silent:

        1. There is NO live filter. The SQL's existence test is over every
           version of every edge, and it has to be: a superseded edge is still
           a row, deleting its node would orphan it, and treating a node as
           unreferenced because its only edge was retracted deletes an entity
           that history still points at.
        2. The SQL omits `group_id` on the inner FACT scan, relying on
           graphid being globally unique. A per-scope CSR holds only this
           scope's edges, which is the same answer by construction rather than
           by that assumption - and the assumption is one the audit lists as
           becoming a cross-tenant bug the moment ids are scope-local.
        """
        # Only ids this scope actually holds. The SQL selects FROM "Node",
        # so a candidate that is not a node produces no row and is not an
        # orphan - while a degree-only test scores it 0 and reports it as
        # one. That difference is invisible until an erasure plan lists a
        # node that does not exist and the operator approving the plan reads
        # it as something it is about to lose.
        wanted = self.node_ids[self.local_nodes(node_ids)]
        remaining = self.degree(wanted, temporal=False, exclude=erased)
        return [int(n) for n, deg in zip(wanted, remaining, strict=True) if deg == 0]

    # ---- the orientation-aware causal hop --------------------------------

    def _oriented(self, upstream: bool) -> tuple[np.ndarray, np.ndarray]:
        """`(known, wanted)` endpoint arrays for a hop, as local node indices.

        This is `causality._causal_step`'s CASE, done once over the whole edge
        array instead of once per row in SQL:

            cause  = start_id if causal_hint IN CAUSE_IS_SOURCE else end_id
            effect = end_id   if causal_hint IN CAUSE_IS_SOURCE else start_id

        The orientation is the entire point of the hint. `(A)-[led_to]->(B)`
        and `(B)-[caused_by]->(A)` are one claim written from opposite ends,
        and a walk that trusted the arrow would follow one and miss the other.
        Walking upstream means matching the frontier against the EFFECT and
        taking the cause; downstream is the mirror.
        """
        a = self._seg.arrays
        source_is_cause = np.isin(a["hint"], list(CAUSE_IS_SOURCE_CODES))
        cause = np.where(source_is_cause, a["src"], a["dst"]).astype(np.int64)
        effect = np.where(source_is_cause, a["dst"], a["src"]).astype(np.int64)
        return (effect, cause) if upstream else (cause, effect)

    def causal_step(
        self,
        node_ids: Iterable[int],
        *,
        upstream: bool,
        as_of: int | None = None,
    ) -> list[tuple[int, int, int, str]]:
        """One hop along typed edges: `(edge_id, from_node, to_node, hint)`.

        Reproduces `causality._causal_step` exactly, including its exclusions:
        an edge with no hint is not part of a chain, and `contradicts` is
        symmetric so walking it would grow a chain in a direction causality
        does not run. Ordered by edge id, which is what `ORDER BY e.id` gives
        and what makes the BFS above it reproducible.

        Scanned over the whole edge array rather than gathered from the
        frontier's incidence slots. Both are correct; this one is one pass of
        vectorised numpy over arrays already in the page cache, and it is the
        form that stays simple when the frontier is most of the scope - which
        is the case `_walk` reaches by hop three.
        """
        frontier = self.local_nodes(node_ids)
        if frontier.size == 0 or self.n_edges == 0:
            return []
        a = self._seg.arrays
        known, wanted = self._oriented(upstream)
        eligible = (
            self.live(as_of)
            & (a["hint"] != HINT_NONE)
            & (a["hint"] != HINT_CONTRADICTS)
            & np.isin(known, frontier)
        )
        # flatnonzero returns ascending local indices, which are ascending
        # external edge ids. No sort needed and none performed, so the order
        # cannot drift from `ORDER BY e.id` through a later change to a
        # comparator that does not exist.
        found = np.flatnonzero(eligible)
        return [
            (
                int(self.edge_ids[e]),
                int(self.node_ids[known[e]]),
                int(self.node_ids[wanted[e]]),
                HINT_NAMES[int(a["hint"][e])],
            )
            for e in found
        ]

    def causal_chains(
        self,
        seed_node_ids: Sequence[int],
        *,
        upstream: bool,
        max_hops: int,
        as_of: int | None = None,
    ) -> list[list[tuple[int, str]]]:
        """Bounded BFS over typed edges, one chain per edge reached.

        A line-for-line reproduction of `causality._walk`, down to the two
        sets and the `came_from` chain reconstruction, because the thing that
        licenses replacing a reader is agreeing with it - and the way to agree
        with an algorithm is to be it, not to be equivalent to it.

        `expanded` is nodes already used as a starting point and is what stops
        a cycle: A causes B causes A is a thing a store can contain, and
        without it the walk runs to max_hops reporting the same pair over and
        over. `used` is edges already reported, so a diamond reports its fact
        once, by the route that arrived first - which is the shortest.
        """
        came_from: dict[int, int | None] = {}
        reached_by: dict[int, int] = {}
        used: set[int] = set()
        expanded: set[int] = set()
        frontier = {int(n) for n in seed_node_ids}
        chains: list[list[tuple[int, str]]] = []

        for _ in range(max_hops):
            frontier -= expanded
            if not frontier:
                break
            found = self.causal_step(sorted(frontier), upstream=upstream, as_of=as_of)
            expanded |= frontier
            next_frontier: set[int] = set()
            for edge, from_node, to_node, hint in found:
                if edge in used:
                    continue
                used.add(edge)
                came_from[edge] = reached_by.get(from_node)
                reached_by.setdefault(to_node, edge)
                next_frontier.add(to_node)

                chain: list[tuple[int, str]] = [(edge, hint)]
                cursor = came_from[edge]
                while cursor is not None:
                    chain.append((cursor, ""))
                    cursor = came_from.get(cursor)
                chains.append(list(reversed(chain)))
            frontier = next_frontier
        return chains

    def contradictions(
        self, node_ids: Iterable[int], *, as_of: int | None = None
    ) -> list[int]:
        """Live edges hinted `contradicts` incident to any of these nodes.

        `causality._contradictions`. Incidence is undirected here because the
        relation is symmetric - the SQL says `start_id = ANY(...) OR
        end_id = ANY(...)` and means it.
        """
        frontier = self.local_nodes(node_ids)
        if frontier.size == 0 or self.n_edges == 0:
            return []
        a = self._seg.arrays
        touches = np.isin(a["src"].astype(np.int64), frontier) | np.isin(
            a["dst"].astype(np.int64), frontier
        )
        hit = np.flatnonzero(
            self.live(as_of) & (a["hint"] == HINT_CONTRADICTS) & touches
        )
        return [int(self.edge_ids[e]) for e in hit]

    # ---- the two expansion channels --------------------------------------

    def expand(
        self,
        seed_edge_ids: Sequence[int],
        limit: int,
        *,
        as_of: int | None = None,
    ) -> list[int]:
        """Facts one undirected hop from these facts, best seed rank first.

        `query_memory._graph_candidates`, depth one. Seeds are excluded - they
        are already in the other candidate lists - and a neighbour reached
        from several seeds takes the best seed's rank, so a neighbour of the
        top-ranked fact outranks a neighbour of the fifth.

        Within one seed's neighbours the order is edge id ascending. That tie
        break used to be made by accident, by whatever order Postgres produced
        rows in, and the comment on it is the one worth preserving: edge id is
        arbitrary as a relevance signal and that is exactly why it is used -
        arbitrary and FIXED, so a rerun of the eval scores the same thing.
        """
        _check_limit(limit)
        # `order` maps each DISTINCT seed to its position, and a repeated seed
        # takes its LAST position - which is what the dict comprehension in
        # `_graph_candidates` produces and therefore what the rank has to be.
        # Iterating the input list instead would process a repeated seed twice
        # and keep the better (earlier) rank, so a duplicated seed would
        # promote its neighbours. The SQL cannot do that: its `seeds` CTE is
        # `id = ANY(...)`, which is set membership, so a repeated seed yields
        # one row set at one rank.
        order = {int(e): i for i, e in enumerate(seed_edge_ids)}
        best: dict[int, int] = {}
        for seed, rank in order.items():
            local_seed = self.local_edge(seed)
            if local_seed is None:
                continue
            for edge in self._neighbour_edges(local_seed, as_of):
                if edge in order:
                    continue
                if edge not in best or rank < best[edge]:
                    best[edge] = rank
        return [e for e, _ in sorted(best.items(), key=lambda kv: (kv[1], kv[0]))][:limit]

    def authored_candidates(
        self,
        seed_edge_ids: Sequence[int],
        limit: int,
        *,
        as_of: int | None = None,
    ) -> list[int]:
        """Facts reachable from these facts along an AUTHORED link, two tiers.

        `authored.candidates`, which is the genuine depth-2 reader: seeds ->
        their entities -> any live edge there carrying a `causal_hint` (tier
        1, the link itself) -> any live edge on that link's far entity (tier
        2, what the link points at).

        `contradicts` is deliberately included, unlike in the causal walk: a
        fact that contradicts what matched is among the most useful things an
        answer can carry, and it is excluded from `_causal_step` only because
        a contradiction is not a step in a chain. Retrieval is not walking a
        chain.

        Best tier wins, then best seed rank, then edge id - so a fact reached
        both as a link and as a far fact is ranked by the stronger of the two
        reasons rather than by whichever row arrived first.
        """
        _check_limit(limit)
        order = {int(e): i for i, e in enumerate(seed_edge_ids)}
        a = self._seg.arrays
        best: dict[int, tuple[int, int]] = {}

        def offer(edge: int, rank: tuple[int, int]) -> None:
            if edge in order:
                return
            if edge not in best or rank < best[edge]:
                best[edge] = rank

        # One pass per DISTINCT seed at its last position; see `expand`.
        for seed, rank in order.items():
            local_seed = self.local_edge(seed)
            if local_seed is None:
                continue
            # Both endpoints, as a set. The SQL's `ends` CTE is a UNION ALL,
            # so a self-loop seed yields the same node twice - but the `links`
            # CTE above it is DISTINCT on (seed, link, far_node) and the far
            # node depends only on which node is being stood on, so the
            # duplicate row collapses and a set is the same answer.
            ends = {int(a["src"][local_seed]), int(a["dst"][local_seed])}
            for node in ends:
                for link in self.incident_local(np.asarray([node], dtype=np.int64),
                                                as_of=as_of):
                    if a["hint"][link] == HINT_NONE:
                        continue
                    offer(int(self.edge_ids[link]), (1, rank))
                    # CASE WHEN link.start_id = ends.node THEN link.end_id
                    #      ELSE link.start_id END
                    # A self-loop at `node` takes the first arm and lands back
                    # on `node`, which is what the SQL does too.
                    far = (
                        int(a["dst"][link])
                        if int(a["src"][link]) == node
                        else int(a["src"][link])
                    )
                    for edge in self.incident_local(
                        np.asarray([far], dtype=np.int64), as_of=as_of
                    ):
                        offer(int(self.edge_ids[edge]), (2, rank))
        return [e for e, _ in sorted(best.items(), key=lambda kv: (kv[1], kv[0]))][:limit]

    def _neighbour_edges(self, local_seed: int, as_of: int | None) -> list[int]:
        """Live external edge ids incident to either endpoint of this edge."""
        a = self._seg.arrays
        ends = np.unique(
            np.asarray(
                [int(a["src"][local_seed]), int(a["dst"][local_seed])], dtype=np.int64
            )
        )
        return [
            int(self.edge_ids[e]) for e in self.incident_local(ends, as_of=as_of)
        ]

    def close(self) -> None:
        self._seg.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _check_limit(limit: int) -> None:
    """A negative limit is refused rather than reproduced.

    Both readers this replaces end `[:limit]`, and Python reads a negative
    slice bound from the far end - so `limit=-1` silently drops the LAST
    candidate instead of returning nothing, and `limit=0` and `limit=-0` do
    different things from `limit=-5`. Nothing passes a negative limit today;
    this is the one place the structure deliberately does not reproduce the
    SQL readers, because reproducing an off-by-the-whole-list is not parity,
    it is inheriting a defect.
    """
    if limit < 0:
        raise EchoIndexError(
            f"limit={limit}. A negative limit does not mean 'no results': "
            "`[:limit]` counts from the end, so it silently drops that many "
            "candidates from a list it otherwise returns in full."
        )


def _as_ids(values: Iterable[int]) -> np.ndarray:
    """External ids as int64, refusing anything that does not fit.

    A float64 id at or above 2**53 has already lost the bit that distinguishes
    it from its neighbour by the time it gets here, so the test is on
    magnitude rather than on round-tripping. The index layer learned this the
    expensive way: matching a neighbouring id is a cross-fact leak, not a
    ranking quirk, and here it would be a traversal that walks from somebody
    else's node.
    """
    arr = np.asarray(list(values) if not isinstance(values, np.ndarray) else values)
    if arr.size == 0:
        return np.empty(0, dtype=np.int64)
    if arr.dtype.kind == "f":
        if np.abs(arr).max() >= 2.0**53:
            raise EchoIndexError(
                "an id at or above 2**53 arrived as a float. int64 ids are not "
                "all representable in float64, so this value may already be its "
                "neighbour rather than the id meant. Pass int."
            )
        if not np.array_equal(arr, np.rint(arr)):
            raise EchoIndexError("a non-integral float is not an id")
    elif arr.dtype.kind not in ("i", "u"):
        # str is the shape that actually turns up: every existing reader
        # carries fact ids as decimal strings because that is what AGE's
        # `id::text` produces and what crosses the MCP boundary.
        try:
            arr = arr.astype(np.int64)
        except (TypeError, ValueError) as exc:
            raise EchoIndexError(f"not an id: {exc}") from exc
    return np.ascontiguousarray(arr.astype(np.int64))


def publish_graph(
    root: Path,
    group_id: str,
    *,
    node_ids: np.ndarray,
    edge_ids: np.ndarray,
    src: np.ndarray,
    dst: np.ndarray,
    t_valid: np.ndarray,
    t_invalid: np.ndarray,
    hint: np.ndarray,
    conf: np.ndarray,
    watermark: int | None = None,
    source_version: int | None = None,
) -> GraphManifest:
    """Build the CSR for one scope, write it, and make it current.

    `src` and `dst` are LOCAL node indices into `node_ids`; the caller has
    already resolved them, because the builder has the mapping in hand from
    the query it just ran and rebuilding it here would be a second copy of the
    same resolution.

    Segment first, manifest second, exactly as `vector.publish` does it: a
    reader between the two sees the old generation, which is complete and
    correct, just not the newest. There is no window in which the manifest
    names a file that is not fully on disk.
    """
    node_ids = np.ascontiguousarray(node_ids, dtype=np.int64)
    edge_ids = np.ascontiguousarray(edge_ids, dtype=np.int64)
    src = np.ascontiguousarray(src, dtype=np.int32)
    dst = np.ascontiguousarray(dst, dtype=np.int32)
    indptr, indices, inc_edge = build_csr(node_ids, src, dst)

    d = scope_dir(root, group_id)
    secure_dir(d)

    # The same whole-scope lock the vector segments use, for the same reason:
    # publishing is read-modify-write on a generation counter, and two
    # concurrent publishers both read the same current generation, both write
    # the same filename, and the second manifest wins - so one caller's work
    # is discarded and neither is told. Sharing the lock file with Echo Index
    # serialises a graph publish against a vector publish for the same scope,
    # which costs nothing: both are rebuilds of the same scope and nothing
    # runs them concurrently on purpose.
    with publish_lock(d):
        current = _read_graph_manifest(root, group_id)
        generation = (current.generation + 1) if current else 1
        name = f"graph-{generation:06d}.egr"
        write_graph_segment(
            d / name,
            node_ids=node_ids,
            indptr=indptr,
            indices=indices,
            inc_edge=inc_edge,
            edge_ids=edge_ids,
            src=src,
            dst=dst,
            t_valid=np.ascontiguousarray(t_valid, dtype=np.int64),
            t_invalid=np.ascontiguousarray(t_invalid, dtype=np.int64),
            hint=np.ascontiguousarray(hint, dtype=np.int8),
            conf=np.ascontiguousarray(conf, dtype=np.float32),
        )
        manifest = GraphManifest(
            group_id=group_id,
            generation=generation,
            segment=name,
            n_nodes=int(node_ids.shape[0]),
            n_edges=int(edge_ids.shape[0]),
            watermark=int(time.time()) if watermark is None else int(watermark),
            source_version=None if source_version is None else int(source_version),
        )
        write_manifest_atomically(d, GRAPH_MANIFEST_NAME, manifest.to_json())
    return manifest


def collect_graphs(root: Path, group_id: str, *, keep: int = 1) -> list[str]:
    """Remove graph segments older than the current generation."""
    if keep < 0:
        raise EchoIndexError(
            f"keep={keep}. A negative keep puts the collection floor ABOVE the "
            "current generation, so the live segment is deleted and the "
            "manifest is left naming a file that is gone."
        )
    manifest = _read_graph_manifest(root, group_id)
    if manifest is None:
        return []
    return collect_generations(
        scope_dir(root, group_id), SEGMENT_GLOB, manifest.generation - keep
    )


def _read_graph_manifest(root: Path, group_id: str) -> GraphManifest | None:
    try:
        return GraphManifest.from_json(
            (scope_dir(root, group_id) / GRAPH_MANIFEST_NAME).read_text()
        )
    except FileNotFoundError:
        return None


__all__ = [
    "ALIGN",
    "CAUSE_IS_SOURCE_CODES",
    "HEADER_BYTES",
    "HINT_CODES",
    "HINT_CONTRADICTS",
    "HINT_NAMES",
    "HINT_NONE",
    "MAX_LOCAL",
    "GraphBuildError",
    "GraphManifest",
    "GraphSegment",
    "ScopeGraph",
    "build_csr",
    "collect_graphs",
    "graph_sections",
    "publish_graph",
    "write_graph_segment",
]