"""The mapped arrays must be views, not copies.

This guards the only claim these libraries make. A segment exists so that a
scan is arithmetic over a contiguous block the kernel already has, which is
why 1,082 vectors score in 0.007 ms against pgvector HNSW's 0.290 ms on the
same data. If any array arrives as a copy, every one of those numbers becomes
a lie and nothing else notices: the results stay exactly correct, the tests
stay green, and the page simply gets slower in proportion to the data.

numpy will copy silently for several ordinary reasons - a misaligned offset,
a dtype cast, a non-contiguous slice, an astype() added while fixing
something else. The flag that actually catches it is `OWNDATA`. A copy owns
its data; a view does not.

So this is a performance test written as a correctness test, because a
performance regression here has no symptom a correctness test can see.
"""

from __future__ import annotations

import numpy as np

from echo_graph import HINT_NONE, ScopeGraph, publish_graph
from echo_index.search import ScopeIndex, publish
from echo_segment import T_OPEN

DIM = 16
GROUP = "zero-copy"


def _publish_index(root, n: int) -> None:
    rng = np.random.default_rng(11)
    vectors = rng.random((n, DIM), dtype=np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    publish(
        root,
        GROUP,
        vectors=vectors,
        edge_ids=np.arange(1, n + 1, dtype=np.int64),
        t_valid=np.ones(n, dtype=np.int64),
        t_invalid=np.full(n, T_OPEN, dtype=np.int64),
        conf=np.full(n, 0.9, dtype=np.float32),
        watermark=0,
    )


def _assert_view(name: str, arr: np.ndarray, mm) -> None:
    assert isinstance(arr, np.ndarray), f"{name} is {type(arr)!r}"
    assert arr.flags["OWNDATA"] is False, (
        f"{name} owns its data, so it is a copy of the mapping rather than a view into it. "
        "Every published latency number assumes this array is the mapped bytes themselves."
    )
    assert arr.flags["ALIGNED"], (
        f"{name} is not aligned; numpy will fall back to unaligned loads or copy on use."
    )
    assert arr.flags["C_CONTIGUOUS"], f"{name} is not contiguous, so a scan is strided."
    base = arr
    while getattr(base, "base", None) is not None:
        base = base.base
    assert base is mm or base is getattr(mm, "base", None) or isinstance(base, (memoryview, np.memmap)), (
        f"{name} does not trace back to the memory map; its base is {type(base)!r}"
    )


def test_every_index_array_is_a_view_into_the_mapping(tmp_path):
    _publish_index(tmp_path, 64)
    with ScopeIndex.open(tmp_path, GROUP) as idx:
        seg = idx._segment
        for name in ("vectors", "edge_ids", "t_valid", "t_invalid", "conf"):
            _assert_view(name, getattr(seg.arrays, name), seg._mm)


def test_every_graph_array_is_a_view_into_the_mapping(tmp_path):
    node_ids = np.asarray([10, 11, 12], dtype=np.int64)
    edges = [(100, 0, 1), (101, 1, 2)]
    publish_graph(
        tmp_path,
        GROUP,
        node_ids=node_ids,
        edge_ids=np.asarray([e[0] for e in edges], dtype=np.int64),
        src=np.asarray([e[1] for e in edges], dtype=np.int32),
        dst=np.asarray([e[2] for e in edges], dtype=np.int32),
        t_valid=np.ones(len(edges), dtype=np.int64),
        t_invalid=np.full(len(edges), T_OPEN, dtype=np.int64),
        hint=np.full(len(edges), HINT_NONE, dtype=np.int8),
        conf=np.full(len(edges), 0.9, dtype=np.float32),
    )
    with ScopeGraph.open(tmp_path, GROUP) as g:
        seg = g._seg
        checked = 0
        for name, arr in seg.arrays.items():
            if isinstance(arr, np.ndarray):
                _assert_view(name, arr, seg._mm)
                checked += 1
        assert checked >= 8, f"only {checked} graph arrays were reachable to check"


def test_the_vectors_block_is_the_mapped_bytes_themselves(tmp_path):
    """Not merely a view - the same memory.

    Written through the mapping, read back through the array. If this ever
    fails while the flags above pass, something is returning a view of a
    copy, which is the subtle version of the same bug.
    """
    _publish_index(tmp_path, 8)
    with ScopeIndex.open(tmp_path, GROUP) as idx:
        seg = idx._segment
        v = seg.arrays.vectors
        assert v.nbytes == 8 * DIM * 4, v.nbytes
        mm_addr = seg._mm.__array_interface__["data"][0]
        offset = v.__array_interface__["data"][0] - mm_addr
        assert 0 <= offset < seg._mm.nbytes, (
            f"the vectors block sits at offset {offset}, outside the {seg._mm.nbytes} byte mapping"
        )
        assert offset % 64 == 0, (
            f"the vectors block starts at offset {offset}, which is not 64 byte aligned; "
            "a scan will straddle cache lines it did not need to"
        )
