"""Echo Index, against the one property that justifies it: exactness.

The claim this index makes is not "fast enough" or "recall 0.99". It is that
`search` returns precisely what a brute-force scan returns, every time, with
no parameter that can change the answer. A test suite for it therefore has to
compare against brute force on data shaped like the real store, rather than
assert that some configured number came back.

That distinction is the reason this file exists in the shape it does. The
defect that started this work was an index whose setting was documented,
justified with a table, and never checked against the answer it produced.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from echo_memory.index.segment import (
    T_OPEN,
    Segment,
    SegmentError,
    write_segment,
)
from echo_memory.index.vector import (
    EchoIndexError,
    Manifest,
    ScopeIndex,
    collect,
    publish,
    scope_dir,
)

DIM = 384


def _unit(rng: np.random.Generator, n: int, dim: int = DIM) -> np.ndarray:
    """Unit-norm rows, like the encoder produces. The index assumes it, so a
    fixture that quietly produced unnormalised rows would make every cosine
    assertion below meaningless."""
    v = rng.standard_normal((n, dim)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return np.ascontiguousarray(v)


def _scope(rng, n, *, t_valid=None, t_invalid=None):
    vectors = _unit(rng, n)
    return {
        "vectors": vectors,
        "edge_ids": np.arange(1000, 1000 + n, dtype=np.int64),
        "t_valid": (
            np.zeros(n, dtype=np.int64) if t_valid is None
            else np.asarray(t_valid, dtype=np.int64)
        ),
        "t_invalid": (
            np.full(n, T_OPEN, dtype=np.int64) if t_invalid is None
            else np.asarray(t_invalid, dtype=np.int64)
        ),
        "conf": np.ones(n, dtype=np.float32),
    }


def _brute(vectors, edge_ids, q, k, *, mask=None):
    """What the answer is. Deliberately written a different way from the
    implementation - a full sort rather than argpartition, Python tuples
    rather than lexsort - so that a shared mistake cannot make both agree."""
    scores = vectors.astype(np.float64) @ q.astype(np.float64)
    rows = [
        (float(s), int(e))
        for i, (s, e) in enumerate(zip(scores, edge_ids))
        if mask is None or mask[i]
    ]
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [(e, s) for s, e in rows[:k]]


# --------------------------------------------------------------------------
# The segment format
# --------------------------------------------------------------------------


def test_segment_round_trips_every_array(tmp_path):
    rng = np.random.default_rng(1)
    data = _scope(rng, 50)
    path = tmp_path / "s.eix"
    write_segment(path, **data)

    with Segment(path) as seg:
        assert seg.n == 50
        assert seg.dim == DIM
        np.testing.assert_array_equal(seg.arrays.vectors, data["vectors"])
        np.testing.assert_array_equal(seg.arrays.edge_ids, data["edge_ids"])
        np.testing.assert_array_equal(seg.arrays.t_valid, data["t_valid"])
        np.testing.assert_array_equal(seg.arrays.t_invalid, data["t_invalid"])
        np.testing.assert_array_equal(seg.arrays.conf, data["conf"])


def test_segment_rejects_wrong_dtype_rather_than_casting(tmp_path):
    """An implicit cast here would hide a caller that built float64 vectors,
    and the file would be twice the size with no error anywhere."""
    rng = np.random.default_rng(2)
    data = _scope(rng, 4)
    data["vectors"] = data["vectors"].astype(np.float64)
    with pytest.raises(SegmentError, match="dtype"):
        write_segment(tmp_path / "s.eix", **data)


def test_segment_refuses_a_truncated_file(tmp_path):
    """A short read is the shape a torn write takes, and the arrays are
    positional: scoring it would pair one fact's vector with another's id."""
    rng = np.random.default_rng(3)
    path = tmp_path / "s.eix"
    write_segment(path, **_scope(rng, 100))
    full = path.read_bytes()
    path.write_bytes(full[: len(full) // 2])
    with pytest.raises(SegmentError, match="[Tt]runcated|needs"):
        Segment(path)


def test_segment_refuses_a_foreign_file(tmp_path):
    path = tmp_path / "s.eix"
    path.write_bytes(b"not an echo segment" + b"\x00" * 200)
    with pytest.raises(SegmentError, match="not an Echo segment"):
        Segment(path)


def test_segment_refuses_a_future_format_version(tmp_path):
    rng = np.random.default_rng(4)
    path = tmp_path / "s.eix"
    write_segment(path, **_scope(rng, 4))
    raw = bytearray(path.read_bytes())
    raw[8:12] = (99).to_bytes(4, "little")
    path.write_bytes(bytes(raw))
    with pytest.raises(SegmentError, match="format version 99"):
        Segment(path)


def test_segment_write_leaves_no_temp_file_behind(tmp_path):
    rng = np.random.default_rng(5)
    write_segment(tmp_path / "s.eix", **_scope(rng, 10))
    assert [p.name for p in tmp_path.iterdir()] == ["s.eix"]


def test_a_failed_write_does_not_replace_the_previous_generation(tmp_path):
    """The publish contract: readers see the whole old segment or the whole
    new one. A write that raises must leave the old one intact."""
    rng = np.random.default_rng(6)
    path = tmp_path / "s.eix"
    write_segment(path, **_scope(rng, 10))
    before = path.read_bytes()

    bad = _scope(rng, 10)
    bad["conf"] = bad["conf"].astype(np.float64)
    with pytest.raises(SegmentError):
        write_segment(path, **bad)

    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["s.eix"]


# --------------------------------------------------------------------------
# Search: the exactness property
# --------------------------------------------------------------------------


@pytest.mark.parametrize("n", [1, 7, 499, 512, 1082])
def test_search_is_exactly_brute_force(tmp_path, n):
    """The live store's real scopes are 1082, 512 and 499. There is no
    selectivity at which this degrades, because there is no approximation to
    degrade - but the sizes are the real ones anyway, so a regression shows up
    at the shape it would ship at."""
    rng = np.random.default_rng(100 + n)
    data = _scope(rng, n)
    publish(tmp_path, "g", **data)

    with ScopeIndex.open(tmp_path, "g") as idx:
        for _ in range(20):
            q = _unit(rng, 1)[0]
            got = [(h.edge_id, h.score) for h in idx.search(q, 10)]
            want = _brute(data["vectors"], data["edge_ids"], q, 10)
            assert [e for e, _ in got] == [e for e, _ in want]
            for (_, g), (_, w) in zip(got, want):
                assert g == pytest.approx(w, abs=1e-5)


def test_recall_is_one_at_the_selectivity_that_broke_hnsw(tmp_path):
    """0.05% selectivity - ten relevant rows among twenty thousand - is where
    the shipped HNSW index returned 0.633 of what a scan returned. Here the
    comparison is not against a scan, it IS the scan, so the only thing this
    can catch is a filtering bug. That is worth catching: the filter is the
    part that replaced the index's hardest job."""
    rng = np.random.default_rng(7)
    n = 20_000
    data = _scope(rng, n)
    # Ten rows in one scope; the rest invalid, standing in for other tenants.
    t_invalid = np.full(n, 1_000, dtype=np.int64)
    t_invalid[:10] = T_OPEN
    data["t_invalid"] = t_invalid
    publish(tmp_path, "g", **data)

    with ScopeIndex.open(tmp_path, "g") as idx:
        for _ in range(10):
            q = _unit(rng, 1)[0]
            got = {h.edge_id for h in idx.search(q, 10)}
            assert got == set(data["edge_ids"][:10].tolist())


def test_as_of_matches_the_sql_predicate(tmp_path):
    """`t_valid <= as_of < t_invalid`, and None means t_invalid is open. These
    are the two predicates `live_clause` emits; an as-of read that is merely
    equivalent to the SQL is a second implementation waiting to drift."""
    rng = np.random.default_rng(8)
    data = _scope(rng, 6)
    data["t_valid"] = np.array([0, 0, 100, 100, 200, 200], dtype=np.int64)
    data["t_invalid"] = np.array(
        [100, T_OPEN, 200, T_OPEN, 300, T_OPEN], dtype=np.int64
    )
    publish(tmp_path, "g", **data)
    ids = data["edge_ids"]

    with ScopeIndex.open(tmp_path, "g") as idx:
        q = _unit(rng, 1)[0]

        live_now = {h.edge_id for h in idx.search(q, 10)}
        assert live_now == {int(ids[1]), int(ids[3]), int(ids[5])}

        at_150 = {h.edge_id for h in idx.search(q, 10, as_of=150)}
        assert at_150 == {int(ids[1]), int(ids[2]), int(ids[3])}

        at_0 = {h.edge_id for h in idx.search(q, 10, as_of=0)}
        assert at_0 == {int(ids[0]), int(ids[1])}

        # The boundary: t_valid <= as_of is inclusive, t_invalid > as_of is
        # exclusive. At exactly 100, row 0 has just ended and row 2 has just
        # begun.
        at_100 = {h.edge_id for h in idx.search(q, 10, as_of=100)}
        assert int(ids[0]) not in at_100
        assert int(ids[2]) in at_100


def test_ties_break_by_edge_id_so_two_runs_agree(tmp_path):
    """Duplicate vectors are real - restatement writes the same fact text
    twice - and an unspecified order among them is a result that changes
    between runs for no reason a reader can see."""
    rng = np.random.default_rng(9)
    one = _unit(rng, 1)
    data = _scope(rng, 5)
    data["vectors"] = np.ascontiguousarray(np.repeat(one, 5, axis=0))
    data["edge_ids"] = np.array([50, 10, 40, 20, 30], dtype=np.int64)
    publish(tmp_path, "g", **data)

    with ScopeIndex.open(tmp_path, "g") as idx:
        got = [h.edge_id for h in idx.search(one[0], 5)]
        assert got == [10, 20, 30, 40, 50]
        assert got == [h.edge_id for h in idx.search(one[0], 5)]


def test_floor_and_only_narrow_the_result(tmp_path):
    rng = np.random.default_rng(10)
    data = _scope(rng, 200)
    publish(tmp_path, "g", **data)

    with ScopeIndex.open(tmp_path, "g") as idx:
        q = _unit(rng, 1)[0]
        assert all(h.score >= 0.05 for h in idx.search(q, 50, floor=0.05))

        keep = data["edge_ids"][:5]
        got = {h.edge_id for h in idx.search(q, 50, only=keep)}
        assert got <= set(keep.tolist())

        both = idx.search(q, 50, only=keep, floor=-1.0)
        assert len(both) == 5


def test_limit_larger_than_the_scope_returns_everything_live(tmp_path):
    rng = np.random.default_rng(11)
    data = _scope(rng, 3)
    publish(tmp_path, "g", **data)
    with ScopeIndex.open(tmp_path, "g") as idx:
        assert len(idx.search(_unit(rng, 1)[0], 999)) == 3


def test_an_empty_or_fully_superseded_scope_returns_nothing(tmp_path):
    rng = np.random.default_rng(12)
    data = _scope(rng, 4)
    data["t_invalid"] = np.full(4, 50, dtype=np.int64)
    publish(tmp_path, "g", **data)
    with ScopeIndex.open(tmp_path, "g") as idx:
        assert idx.search(_unit(rng, 1)[0], 10) == []


def test_a_wrong_sized_query_is_refused_not_broadcast(tmp_path):
    rng = np.random.default_rng(13)
    publish(tmp_path, "g", **_scope(rng, 4))
    with ScopeIndex.open(tmp_path, "g") as idx, pytest.raises(EchoIndexError, match="shape"):
        idx.search(np.ones(7, dtype=np.float32), 5)


def test_the_scan_ceiling_is_an_error_not_a_slowdown(tmp_path):
    """Crossing it still returns the right answer, so the failure it prevents
    is a scope that quietly grew until queries got slow and nobody attributed
    it. Surfacing beats absorbing."""
    rng = np.random.default_rng(14)
    publish(tmp_path, "g", **_scope(rng, 300))
    with ScopeIndex.open(tmp_path, "g") as idx:
        with pytest.raises(EchoIndexError, match="scan ceiling"):
            idx.search(_unit(rng, 1)[0], 5, max_scan=100)
        assert len(idx.search(_unit(rng, 1)[0], 5, max_scan=1000)) == 5


# --------------------------------------------------------------------------
# Generations
# --------------------------------------------------------------------------


def test_publish_advances_the_generation_and_swaps_atomically(tmp_path):
    rng = np.random.default_rng(15)
    m1 = publish(tmp_path, "g", **_scope(rng, 5))
    m2 = publish(tmp_path, "g", **_scope(rng, 9))
    assert (m1.generation, m2.generation) == (1, 2)
    assert m1.segment != m2.segment

    with ScopeIndex.open(tmp_path, "g") as idx:
        assert idx.n == 9
        assert idx.manifest.generation == 2


def test_a_reader_open_across_a_publish_keeps_its_generation(tmp_path):
    """The reason old segments can be collected without coordinating with
    readers: a mapping survives the rename, and on POSIX it survives the
    unlink."""
    rng = np.random.default_rng(16)
    data = _scope(rng, 6)
    publish(tmp_path, "g", **data)
    q = _unit(rng, 1)[0]

    with ScopeIndex.open(tmp_path, "g") as idx:
        before = [h.edge_id for h in idx.search(q, 6)]
        publish(tmp_path, "g", **_scope(rng, 11))
        collect(tmp_path, "g", keep=0)
        assert [h.edge_id for h in idx.search(q, 6)] == before

    with ScopeIndex.open(tmp_path, "g") as idx:
        assert idx.n == 11


def test_an_unbuilt_scope_is_none_not_an_error(tmp_path):
    """The normal state between a scope's first write and its first build.
    The caller's correct response is to fall back to Postgres."""
    assert ScopeIndex.open(tmp_path, "never-built") is None


def test_a_manifest_naming_a_missing_segment_is_an_error(tmp_path):
    rng = np.random.default_rng(17)
    publish(tmp_path, "g", **_scope(rng, 4))
    d = scope_dir(tmp_path, "g")
    next(d.glob("seg-*.eix")).unlink()
    with pytest.raises(EchoIndexError, match="missing"):
        ScopeIndex.open(tmp_path, "g")


def test_a_manifest_disagreeing_with_its_segment_is_an_error(tmp_path):
    rng = np.random.default_rng(18)
    publish(tmp_path, "g", **_scope(rng, 4))
    mpath = scope_dir(tmp_path, "g") / "manifest.json"
    d = json.loads(mpath.read_text())
    d["n"] = 99
    mpath.write_text(json.dumps(d))
    with pytest.raises(EchoIndexError, match="manifest says"):
        ScopeIndex.open(tmp_path, "g")


def test_scope_ids_with_separators_do_not_collide_or_escape(tmp_path):
    """Group ids are opaque caller strings. The live store has
    `user:ayush:agent:claude-code`; a path built from one directly would
    create nested directories, and `../` in one would leave the root."""
    rng = np.random.default_rng(19)
    a, b = "user:ayush:agent:claude-code", "user:ayush:shared"
    publish(tmp_path, a, **_scope(rng, 3))
    publish(tmp_path, b, **_scope(rng, 8))

    assert ScopeIndex.open(tmp_path, a).n == 3
    assert ScopeIndex.open(tmp_path, b).n == 8
    assert scope_dir(tmp_path, a) != scope_dir(tmp_path, b)

    evil = "../../etc/passwd"
    publish(tmp_path, evil, **_scope(rng, 2))
    assert scope_dir(tmp_path, evil).resolve().parent == tmp_path.resolve()


def test_the_manifest_records_the_real_group_id_for_a_human(tmp_path):
    rng = np.random.default_rng(20)
    publish(tmp_path, "user:ayush:shared", **_scope(rng, 3))
    m = Manifest.from_json(
        (scope_dir(tmp_path, "user:ayush:shared") / "manifest.json").read_text()
    )
    assert m.group_id == "user:ayush:shared"


def test_collect_keeps_the_current_generation(tmp_path):
    rng = np.random.default_rng(21)
    for _ in range(4):
        publish(tmp_path, "g", **_scope(rng, 3))
    collect(tmp_path, "g", keep=0)
    d = scope_dir(tmp_path, "g")
    assert [p.name for p in d.glob("seg-*.eix")] == ["seg-000004.eix"]
    assert ScopeIndex.open(tmp_path, "g").n == 3


def test_watermark_is_recorded_so_staleness_is_knowable(tmp_path):
    """A reader that needs read-your-writes unions the segment with Postgres
    over `(watermark, now]`. That contract needs the watermark to come from
    the builder, not from the file's mtime."""
    rng = np.random.default_rng(22)
    m = publish(tmp_path, "g", **_scope(rng, 3), watermark=1_700_000_000)
    assert m.watermark == 1_700_000_000
    assert ScopeIndex.open(tmp_path, "g").watermark == 1_700_000_000
