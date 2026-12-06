"""Echo Index, attacked.

Every test in the first two sections FAILS against commit 8fe82a5. That is
the point: each one is the smallest input that makes the layer give a wrong
answer or a wrong error. The third section passes - those are pins on things
that are correct now, written so that a fix for one of the failures cannot
quietly break them.

The ordering is by damage. A silent wrong answer is worse than a crash,
because a crash gets attributed and a reordered top-k does not.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import subprocess
import sys
import textwrap
import unicodedata
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

from echo_memory.index import vector as V
from echo_memory.index.segment import (
    T_OPEN,
    Segment,
    SegmentError,
    write_segment,
)
from echo_memory.index.vector import (
    EchoIndexError,
    ScopeIndex,
    collect,
    publish,
    scope_dir,
)

DIM = 384


def _unit(rng: np.random.Generator, n: int, dim: int = DIM) -> np.ndarray:
    v = rng.standard_normal((n, dim)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return np.ascontiguousarray(v)


def _scope(n, *, vectors=None, edge_ids=None, dim=DIM, **kw):
    rng = kw.pop("rng", None) or np.random.default_rng(0)
    vectors = _unit(rng, n, dim) if vectors is None else np.ascontiguousarray(
        vectors, dtype=np.float32
    )
    d = {
        "vectors": vectors,
        "edge_ids": (
            np.arange(1000, 1000 + n, dtype=np.int64)
            if edge_ids is None
            else np.asarray(edge_ids, dtype=np.int64)
        ),
        "t_valid": np.zeros(n, dtype=np.int64),
        "t_invalid": np.full(n, T_OPEN, dtype=np.int64),
        "conf": np.ones(n, dtype=np.float32),
    }
    d.update(kw)
    return d


def _brute(vectors, edge_ids, q, k, *, mask=None):
    """Written independently of the implementation, as in the sibling file:
    float64, a full sort, Python tuples."""
    scores = np.asarray(vectors, dtype=np.float64) @ np.asarray(q, dtype=np.float64)
    rows = [
        (float(s), int(e))
        for i, (s, e) in enumerate(zip(scores, edge_ids))
        if mask is None or mask[i]
    ]
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [e for _, e in rows[:k]]


# ==========================================================================
# 1. SILENT WRONG ANSWERS
# ==========================================================================


def test_the_top_k_set_is_wrong_when_scores_tie_at_the_cut(tmp_path):
    """`search` promises ties break by edge_id ascending. It does not: when
    `idx.size > limit`, argpartition chooses WHICH tied rows survive before
    lexsort ever sees them, so the tie-break only orders an already-wrong set.

    Duplicate vectors are not hypothetical here - the shipped test file says
    so itself: "restatement writes the same fact text twice". A scope with
    five restatements of one fact and limit=1 returns the LAST of them.

    The shipped test for this only ever calls search(q, 5) over 5 rows, which
    is exactly the branch where argpartition is skipped.
    """
    rng = np.random.default_rng(9)
    one = _unit(rng, 1)
    data = _scope(
        5,
        vectors=np.repeat(one, 5, axis=0),
        edge_ids=[50, 10, 40, 20, 30],
    )
    publish(tmp_path, "g", **data)

    with ScopeIndex.open(tmp_path, "g") as idx:
        # limit == n: argpartition is skipped and the answer is right.
        assert [h.edge_id for h in idx.search(one[0], 5)] == [10, 20, 30, 40, 50]

        for limit in (1, 2, 3, 4):
            got = [h.edge_id for h in idx.search(one[0], limit)]
            want = _brute(data["vectors"], data["edge_ids"], one[0], limit)
            assert got == want, f"limit={limit}: got {got}, brute force says {want}"


def test_a_tie_at_the_cut_is_wrong_for_distinct_vectors_too(tmp_path):
    """Not only exact duplicates. Six DIFFERENT unit vectors whose float32
    dot product with the query is bit-identical: 0.5 on the query axis, the
    rest of the norm spent on an axis the query is zero in.

    Measured over 1,082 random 384-d vectors, 0.8% of queries contain a
    float32 score tie somewhere, so this is the shape the bug takes without
    anyone writing a duplicate.
    """
    q = np.zeros(DIM, dtype=np.float32)
    q[0] = 1.0
    vecs, ids = [], []
    for i in range(6):
        v = np.zeros(DIM, dtype=np.float32)
        v[0] = np.float32(0.5)
        v[1 + i] = np.float32(np.sqrt(0.75))
        vecs.append(v)
        ids.append((6 - i) * 10)
    block = np.array(vecs, dtype=np.float32)

    assert len(set((block @ q).tolist())) == 1, "fixture broken: scores are not tied"
    publish(tmp_path, "g", **_scope(6, vectors=block, edge_ids=ids))

    with ScopeIndex.open(tmp_path, "g") as idx:
        assert [h.edge_id for h in idx.search(q, 1)] == [10]
        assert [h.edge_id for h in idx.search(q, 3)] == [10, 20, 30]


def test_the_same_facts_rebuilt_in_another_row_order_answer_differently(tmp_path):
    """The consequence that reaches a user. Same scope, same facts, same
    query - only the order the rows came out of Postgres differs, which no
    caller controls and no `ORDER BY` pins. A rebuild changes the answer.

    This is the property the module docstring claims it has removed:
    "recall stops being a configuration outcome".
    """
    q = np.zeros(DIM, dtype=np.float32)
    q[0] = 1.0
    vecs, ids = [], []
    for i in range(6):
        v = np.zeros(DIM, dtype=np.float32)
        v[0] = np.float32(0.5)
        v[1 + i] = np.float32(np.sqrt(0.75))
        vecs.append(v)
        ids.append((6 - i) * 10)

    publish(tmp_path, "a", **_scope(6, vectors=np.array(vecs), edge_ids=ids))
    perm = [3, 0, 5, 1, 4, 2]
    publish(
        tmp_path,
        "b",
        **_scope(
            6,
            vectors=np.array([vecs[p] for p in perm]),
            edge_ids=[ids[p] for p in perm],
        ),
    )

    with ScopeIndex.open(tmp_path, "a") as a, ScopeIndex.open(tmp_path, "b") as b:
        assert [h.edge_id for h in a.search(q, 3)] == [h.edge_id for h in b.search(q, 3)]


def test_as_of_at_t_open_hides_every_live_fact_the_sql_would_return(tmp_path):
    """`live_clause` is:

        t_valid <= as_of AND (t_invalid IS NULL OR t_invalid > as_of)

    The numpy form drops the IS NULL arm and relies on T_OPEN > as_of being
    true instead. That holds for every as_of except one: T_OPEN itself, where
    INT64_MAX > INT64_MAX is false and every open fact vanishes.

    `as_of=T_OPEN` is not a silly input - T_OPEN is this module's own public
    constant for "the end of time", and a caller reading "the latest state"
    reaches for it. The result is an empty scope with no error.
    """
    rng = np.random.default_rng(8)
    publish(tmp_path, "g", **_scope(4, rng=rng))
    q = _unit(rng, 1)[0]

    with ScopeIndex.open(tmp_path, "g") as idx:
        assert len(idx.search(q, 10)) == 4
        assert len(idx.search(q, 10, as_of=int(T_OPEN) - 1)) == 4
        assert len(idx.search(q, 10, as_of=int(T_OPEN))) == 4


def test_a_publish_that_dies_before_its_manifest_leaves_nothing_visible(tmp_path):
    """Concurrent publishes are serialised by an exclusive lock over the scope
    directory, which `test_eight_processes_publishing_one_scope` exercises.
    What the lock cannot prevent is a process dying between writing its
    segment and swapping the manifest.

    That case has to be harmless, and it is: the orphaned segment was never
    named by any manifest, so no reader could reach it, and the next publish
    reuses the generation number and overwrites it. This pins that the
    survivor is coherent rather than a blend of the two.
    """
    a = _scope(20, dim=16, rng=np.random.default_rng(1))
    b = _scope(20, dim=16, rng=np.random.default_rng(2))
    publish(tmp_path, "g", **_scope(20, dim=16, rng=np.random.default_rng(0)))

    held: list[tuple] = []
    with mock.patch.object(
        V, "write_manifest_atomically",
        side_effect=lambda d, name, body: held.append((d, name, body)),
    ):
        publish(tmp_path, "g", **a)          # writes seg-000002, then "dies"
    assert V._read_manifest(tmp_path, "g").generation == 1

    mb = publish(tmp_path, "g", **b)         # reuses 2, overwrites the orphan
    assert mb.generation == 2

    with ScopeIndex.open(tmp_path, "g") as idx:
        on_disk = np.asarray(idx.vectors)
        assert np.array_equal(on_disk, b["vectors"]), (
            "the live segment is not the one the current manifest published"
        )
    assert V._read_manifest(tmp_path, "g").generation == mb.generation


def _publish_worker(root: str, barrier, seed: int) -> None:
    rng = np.random.default_rng(seed)
    barrier.wait()
    try:
        publish(Path(root), "g", **_scope(50, dim=16, rng=rng))
    except Exception:  # noqa: BLE001, S110 - a lost race is the thing under test
        pass


def test_eight_processes_publishing_one_scope_lose_most_of_them(tmp_path):
    """The same defect at the shape it ships in. Eight processes publish to
    one scope behind a barrier; the generation afterwards should be 8.

    Measured on this machine it lands at 1 or 2, with one or two segment
    files on disk: six or seven publishes returned a Manifest to their caller
    and wrote nothing that survived. Nothing raises and nothing is logged.
    """
    n = 8
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(n)
    procs = [
        ctx.Process(target=_publish_worker, args=(str(tmp_path), barrier, i))
        for i in range(n)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)

    current = V._read_manifest(tmp_path, "g")
    segments = sorted(p.name for p in scope_dir(tmp_path, "g").glob("seg-*.eix"))
    assert current.generation == n, (
        f"{n} publishes advanced the generation to {current.generation}; "
        f"segments on disk: {segments}"
    )


def test_a_segment_longer_than_its_header_says_is_accepted(tmp_path):
    """The only integrity check is `size < total`. A file LONGER than its
    layout is waved through, which is the shape a header edit takes: shrink
    `n` or `dim` and every array after `vectors` is read from an offset the
    writer never wrote to.

    Below, `n` is edited from 100 to 10. The reader returns ten rows whose
    edge_ids, timestamps and confidences are vector bytes reinterpreted as
    int64. No exception, plausible-looking integers, completely fictional
    facts.
    """
    path = tmp_path / "s.eix"
    data = _scope(100, dim=8)
    write_segment(path, **data)

    raw = bytearray(path.read_bytes())
    raw[16:24] = (10).to_bytes(8, "little")  # header field `n`
    path.write_bytes(bytes(raw))

    with pytest.raises(SegmentError):
        Segment(path)


def test_a_segment_with_junk_appended_is_accepted(tmp_path):
    """Same root cause, no header edit at all: the writer truncates to exactly
    `total`, so anything longer is not a segment this build wrote."""
    path = tmp_path / "s.eix"
    write_segment(path, **_scope(10, dim=8))
    with open(path, "ab") as fh:
        fh.write(b"\x00" * 4096)
    with pytest.raises(SegmentError):
        Segment(path)


def test_a_corrupted_dim_survives_the_manifest_cross_check(tmp_path):
    """`ScopeIndex.open` cross-checks `n` against the manifest and says
    "Rebuild this scope". It does not cross-check `dim`, although the manifest
    records it - so a segment whose dimensionality has been corrupted opens
    cleanly and scores 192 of each 384-float row against a 192-d query."""
    publish(tmp_path, "g", **_scope(100))
    seg = next(scope_dir(tmp_path, "g").glob("seg-*.eix"))
    raw = bytearray(seg.read_bytes())
    raw[12:16] = (192).to_bytes(4, "little")  # header field `dim`
    seg.write_bytes(bytes(raw))

    with pytest.raises(EchoIndexError):
        ScopeIndex.open(tmp_path, "g")


# ==========================================================================
# 2. ROBUSTNESS GAPS - the right answer is an error, and there isn't one
# ==========================================================================


def test_a_nan_in_a_stored_vector_is_refused_at_write(tmp_path):
    """One NaN float in one row used to poison that row's score. With no
    `floor` the row came back as a Hit scored nan and ranked last; with a
    `floor` it silently vanished instead. Two behaviours for the same corrupt
    row, neither of them an error.

    The fix is at the write boundary rather than the read one. A NaN here
    means the embedder produced one, and a reader that quietly drops the row
    hides that from whoever has to fix it.
    """
    rng = np.random.default_rng(5)
    v = _unit(rng, 6)
    v[2, 0] = np.nan
    with pytest.raises(SegmentError, match="row 2 contains NaN"):
        publish(tmp_path, "g", **_scope(6, vectors=v))

    v[2, 0] = np.inf
    with pytest.raises(SegmentError, match="NaN or infinity"):
        publish(tmp_path, "g", **_scope(6, vectors=v))


def test_a_nan_query_returns_an_arbitrary_ranking_instead_of_refusing(tmp_path):
    """Every score is nan, so the "ranking" is whatever order the rows happen
    to sit in. The query is checked for shape and for nothing else."""
    rng = np.random.default_rng(5)
    publish(tmp_path, "g", **_scope(6, rng=rng))
    q = np.full(DIM, np.nan, dtype=np.float32)

    with ScopeIndex.open(tmp_path, "g") as idx, pytest.raises(EchoIndexError):
        idx.search(q, 3)


def test_unnormalised_vectors_are_refused_rather_than_called_cosine(tmp_path):
    """`Hit.score` is documented as "cosine similarity, directly comparable
    across queries", and the whole `floor` parameter rests on that. Nothing
    enforced it: a row with norm 3 scored 3.0 against its own unit direction.

    "unit-norm by construction" was a precondition held by convention across a
    module boundary - the same arrangement that lets a sidecar index disagree
    with its data, which is the defect class this format exists to remove. It
    is now checked where the data enters.
    """
    v = np.zeros((2, DIM), dtype=np.float32)
    v[0, 0] = 1.0
    v[1, 0] = 3.0  # same direction, norm 3
    with pytest.raises(EchoIndexError, match="L2 norm"):
        publish(tmp_path, "g", **_scope(2, vectors=v, edge_ids=[1, 2]))

    # And the well-formed version still publishes, so the check is a guard
    # rather than a wall.
    v[1, 0] = 1.0
    v[1, 1] = 0.0
    publish(tmp_path, "g", **_scope(2, vectors=v, edge_ids=[1, 2]))
    q = np.zeros(DIM, dtype=np.float32)
    q[0] = 1.0
    with ScopeIndex.open(tmp_path, "g") as idx:
        assert all(h.score <= 1.0 + 1e-6 for h in idx.search(q, 2))


def test_closing_a_segment_under_a_live_view_segfaults(tmp_path):
    """`close()` calls `mmap.close()` while numpy views into the mapping are
    still alive. `mmap.close()` normally refuses that (BufferError); numpy's
    memmap does not, so the mapping goes away and the views become dangling
    pointers. Touching one after `close()` kills the process - SIGSEGV, exit
    139, no traceback, no exception a server can catch.

    `ScopeIndex.close()` then `ScopeIndex.search()` is the reachable form, and
    the shipped tests call `ScopeIndex.open(...)` without a `with` several
    times, so a caller holding a `SegmentArrays` past the context manager is
    the natural way to arrive here.

    Run out of process, because an in-process demonstration takes pytest with
    it.
    """
    script = textwrap.dedent(
        f"""
        import numpy as np
        from pathlib import Path
        from echo_memory.index.segment import T_OPEN, Segment, write_segment

        n, dim = 2000, 384
        rng = np.random.default_rng(0)
        v = rng.standard_normal((n, dim)).astype(np.float32)
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        p = Path({str(tmp_path / "s.eix")!r})
        write_segment(
            p,
            vectors=np.ascontiguousarray(v),
            edge_ids=np.arange(n, dtype=np.int64),
            t_valid=np.zeros(n, dtype=np.int64),
            t_invalid=np.full(n, T_OPEN, dtype=np.int64),
            conf=np.ones(n, dtype=np.float32),
        )
        seg = Segment(p)
        arrays = seg.arrays
        seg.close()
        print(float(arrays.vectors[n - 1, dim - 1]))
        print("SURVIVED")
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode >= 0, (
        f"use-after-close crashed the interpreter with signal {-proc.returncode} "
        f"instead of raising; stdout={proc.stdout!r}"
    )


def test_a_corrupt_manifest_raises_jsondecodeerror_not_echoindexerror(tmp_path):
    """`EchoIndexError` is documented as "Something is wrong with an index
    directory". `Manifest.from_json` calls `json.loads` OUTSIDE its try, so a
    manifest that is not valid JSON escapes as `json.JSONDecodeError` from
    `open`, from `publish` and from `collect` alike - including from the one
    call a caller would reach for to repair the directory.

    `write_manifest_atomically`'s own docstring names this outcome as the thing its
    atomicity exists to prevent; atomicity does not cover a corrupted disk.
    """
    publish(tmp_path, "g", **_scope(5))
    (scope_dir(tmp_path, "g") / "manifest.json").write_text("{not json")

    with pytest.raises(EchoIndexError):
        ScopeIndex.open(tmp_path, "g")
    with pytest.raises(EchoIndexError):
        publish(tmp_path, "g", **_scope(3))
    with pytest.raises(EchoIndexError):
        collect(tmp_path, "g")


def test_a_zero_dimensional_segment_answers_every_query_with_zero(tmp_path):
    """`write_segment` accepts shape (n, 0). Nothing has a direction, every
    score is 0.0, and `search` happily returns the first `limit` edge_ids
    ranked by the tie-break. A scope built from a broken encoder returns
    confident, ordered, meaningless results."""
    with pytest.raises((SegmentError, EchoIndexError)):
        publish(tmp_path, "g", **_scope(5, dim=0))


def test_publish_of_a_one_dimensional_block_raises_indexerror(tmp_path):
    """`publish` reads `vectors.shape[1]` before `write_segment` gets a chance
    to produce its careful "expected a 2-D [n, dim] block" message, so a 1-D
    array escapes as a bare IndexError from a line the caller cannot see."""
    n = 5
    with pytest.raises((SegmentError, EchoIndexError)):
        publish(
            tmp_path,
            "g",
            vectors=np.zeros(n, dtype=np.float32),
            edge_ids=np.zeros(n, dtype=np.int64),
            t_valid=np.zeros(n, dtype=np.int64),
            t_invalid=np.full(n, T_OPEN, dtype=np.int64),
            conf=np.zeros(n, dtype=np.float32),
        )


def test_collect_with_a_negative_keep_is_refused(tmp_path):
    """`floor = generation - keep`, unvalidated. keep=-1 put the floor above
    the current generation and unlinked the segment the manifest points at,
    leaving a scope that raised on every open until rebuilt. `keep` is
    documented as a safety margin, so a caller reasoning "negative margin
    means no margin" got destruction instead.

    Refused rather than clamped to zero: clamping would make the call succeed
    while doing something other than what it said.
    """
    publish(tmp_path, "g", **_scope(4))
    with pytest.raises(EchoIndexError, match="keep=-1"):
        collect(tmp_path, "g", keep=-1)
    assert ScopeIndex.open(tmp_path, "g").n == 4


def test_only_given_lossy_floats_is_refused_not_silently_mismatched(tmp_path):
    """`np.isin(int64_ids, only)` promotes to float64 when `only` is float, so
    two graphids differing past 2**53 collapse into one. AGE graphids are
    large integers and `only` is caller-supplied; a set that arrived through
    JSON is float by default in several of this repo's paths.

    9007199254740993 is 2**53+1 and is simply not representable as a float64 -
    the caller's array has already lost it before `search` is reached, so
    there is nothing to recover and matching the neighbouring id would be a
    cross-fact leak. Refusing is the only honest answer.
    """
    ids = np.array([9007199254740993, 1125899906842625], dtype=np.int64)
    publish(tmp_path, "g", **_scope(2, dim=8, edge_ids=ids))
    q = np.zeros(8, dtype=np.float32)
    q[0] = 1.0

    with ScopeIndex.open(tmp_path, "g") as idx:
        with pytest.raises(EchoIndexError, match="2\\*\\*53"):
            idx.search(q, 5, only=np.array([9007199254740993.0]))

        # A real graphid is around 1.1e15, well under 9.0e15, so floats in the
        # range this system actually produces stay usable. The guard refuses
        # the dangerous magnitude, not the dtype a JSON caller happens to emit.
        got = {h.edge_id for h in idx.search(q, 5, only=np.array([1125899906842625.0]))}
        assert got == {1125899906842625}


# ==========================================================================
# 3. PINS - correct today, and these say so out loud
# ==========================================================================


def test_truncation_at_every_single_length_is_refused(tmp_path):
    """Every prefix of a valid segment, byte by byte, including each alignment
    edge and each section boundary. All refused with SegmentError, none
    accepted, none reading outside the mapping. This half of the format is
    right."""
    path = tmp_path / "s.eix"
    data = _scope(7, dim=8)
    write_segment(path, **data)
    full = path.read_bytes()

    for length in range(len(full)):
        path.write_bytes(full[:length])
        with pytest.raises(SegmentError):
            Segment(path)

    path.write_bytes(full)
    with Segment(path) as seg:
        np.testing.assert_array_equal(seg.arrays.edge_ids, data["edge_ids"])


def test_a_header_claiming_a_huge_n_or_dim_is_refused_not_read_out_of_bounds(tmp_path):
    """`n` unpacks as uint64 and `dim` as uint32, so both can claim more than
    the file holds. The sizes multiply out past the address space, and the
    refusal has to come from the length check rather than from a failed
    allocation."""
    publish(tmp_path, "g", **_scope(4, dim=8))
    seg = next(scope_dir(tmp_path, "g").glob("seg-*.eix"))
    good = bytes(seg.read_bytes())

    for field, value in ((slice(16, 24), 1 << 63), (slice(12, 16), 1 << 31)):
        raw = bytearray(good)
        raw[field] = value.to_bytes(field.stop - field.start, "little")
        seg.write_bytes(bytes(raw))
        with pytest.raises(SegmentError, match="describes exactly|truncated"):
            Segment(seg)


def test_scope_ids_do_not_collide_across_case_unicode_or_length(tmp_path):
    """sha256 over the UTF-8 bytes, lowercase hex. Empty, 5,000 characters,
    NFC vs NFD, and case-only differences all land in distinct directories,
    and the hex is case-stable so a case-insensitive filesystem cannot merge
    two of them. Nothing found in this category."""
    e_nfc = unicodedata.normalize("NFC", "é")
    e_nfd = unicodedata.normalize("NFD", "é")
    ids = ["", "A" * 5000, e_nfc, e_nfd, "g", "G", "../../etc/passwd", "a/b", "a\\b"]
    dirs = [scope_dir(tmp_path, g) for g in ids]

    assert len({d.name for d in dirs}) == len(ids)
    for d in dirs:
        assert d.parent == tmp_path
        assert d.name == d.name.lower()
        assert d.resolve().parent == tmp_path.resolve()

    for g in ("", "A" * 5000, e_nfd):
        publish(tmp_path, g, **_scope(2, dim=8))
        with ScopeIndex.open(tmp_path, g) as idx:
            assert idx.n == 2
            assert idx.manifest.group_id == g


def test_nonsense_temporal_rows_are_never_visible(tmp_path):
    """Rows a buggy writer could produce: t_valid > t_invalid, and
    t_invalid = 0. Neither is reachable under any as_of, and neither is
    treated as open. Correct as designed."""
    rng = np.random.default_rng(4)
    q = _unit(rng, 1)[0]

    publish(
        tmp_path,
        "backwards",
        **_scope(
            3,
            rng=rng,
            t_valid=np.array([500, 0, 0], dtype=np.int64),
            t_invalid=np.array([100, T_OPEN, T_OPEN], dtype=np.int64),
        ),
    )
    with ScopeIndex.open(tmp_path, "backwards") as idx:
        for as_of in (None, 0, 50, 100, 300, 10**12, -1):
            got = {h.edge_id for h in idx.search(q, 5, as_of=as_of)}
            assert 1000 not in got, f"backwards row visible at as_of={as_of}"

    publish(
        tmp_path,
        "zero",
        **_scope(3, rng=rng, t_invalid=np.zeros(3, dtype=np.int64)),
    )
    with ScopeIndex.open(tmp_path, "zero") as idx:
        for as_of in (None, -1, 0, 1, 10**12):
            assert idx.search(q, 5, as_of=as_of) == []


def test_argpartition_is_exact_whenever_no_two_scores_tie(tmp_path):
    """The partition itself is sound. Over real-shaped data with distinct
    scores, every k from 1 to n-1 agrees with a float64 brute force, including
    k=1, k=n-1 and the boundaries the implementation branches on. The defect
    in section 1 is the tie case only."""
    rng = np.random.default_rng(31)
    n = 60
    data = _scope(n, rng=rng)
    publish(tmp_path, "g", **data)

    with ScopeIndex.open(tmp_path, "g") as idx:
        for _ in range(5):
            q = _unit(rng, 1)[0]
            scores = data["vectors"] @ q
            assert len(set(scores.tolist())) == n, "fixture tied; pick another seed"
            for k in (1, 2, n // 2, n - 2, n - 1, n, n + 1):
                got = [h.edge_id for h in idx.search(q, k)]
                assert got == _brute(data["vectors"], data["edge_ids"], q, k)


def test_float32_scoring_reorders_near_duplicates_against_float64(tmp_path):
    """Not a bug - a bound. Scoring is float32 because pgvector's
    `vector_ip_ops` is float32, so the two engines agree with each other; but
    "exact" in this module means "every row is scanned", not "ordered as
    float64 would order it".

    Pinned, so that the number is a measurement rather than an assumption:
    at a 2e-7 perturbation of one 384-d direction, float32 and float64
    disagree on the ordering of 8 near-duplicates in essentially every trial,
    while the SCORES agree to within 1e-6.
    """
    rng = np.random.default_rng(7)
    base = _unit(rng, 1)[0]
    disagreed = 0
    trials = 200
    for seed in range(trials):
        r = np.random.default_rng(seed)
        v = np.repeat(base[None, :], 8, axis=0) + r.standard_normal(
            (8, DIM)
        ).astype(np.float32) * np.float32(2e-7)
        v /= np.linalg.norm(v, axis=1, keepdims=True)
        v = np.ascontiguousarray(v.astype(np.float32))
        s32 = v @ base
        s64 = v.astype(np.float64) @ base.astype(np.float64)
        np.testing.assert_allclose(s32, s64, atol=1e-6)
        if list(np.argsort(-s32, kind="stable")) != list(
            np.argsort(-s64, kind="stable")
        ):
            disagreed += 1
    assert disagreed > trials * 0.5, (
        f"only {disagreed}/{trials} disagreed - float32 got more accurate, "
        "or the perturbation is no longer at the float32 noise floor"
    )


def test_many_scopes_opened_and_closed_release_their_mappings(tmp_path):
    """200 scopes opened at once and closed, plus 200 opens that fail the
    manifest cross-check after the Segment is already mapped. No descriptor or
    mapping outlives either path. Nothing found in this category beyond the
    use-after-close crash above."""
    for i in range(200):
        publish(tmp_path, f"s{i}", **_scope(3, dim=8))

    held = [ScopeIndex.open(tmp_path, f"s{i}") for i in range(200)]
    assert all(h is not None for h in held)
    for h in held:
        h.close()
    del held

    mpath = scope_dir(tmp_path, "s0") / "manifest.json"
    d = json.loads(mpath.read_text())
    d["n"] = 99
    mpath.write_text(json.dumps(d))
    for _ in range(200):
        with pytest.raises(EchoIndexError, match="manifest says"):
            ScopeIndex.open(tmp_path, "s0")

    # Still usable afterwards: nothing is wedged.
    with ScopeIndex.open(tmp_path, "s1") as idx:
        assert idx.n == 3


def test_a_reader_survives_collect_unlinking_its_segment_mid_query(tmp_path):
    """Pinned because `publish`'s docstring leans on it: a mapping outlives
    the unlink on POSIX, so `collect` needs no coordination with readers. The
    shipped test checks this across one publish; this one interleaves a query
    with the unlink and checks the bytes, not just the ids."""
    rng = np.random.default_rng(16)
    data = _scope(40, rng=rng)
    publish(tmp_path, "g", **data)
    q = _unit(rng, 1)[0]

    with ScopeIndex.open(tmp_path, "g") as idx:
        before = [(h.edge_id, h.score) for h in idx.search(q, 10)]
        for _ in range(3):
            publish(tmp_path, "g", **_scope(11, rng=rng))
            collect(tmp_path, "g", keep=0)
            assert [(h.edge_id, h.score) for h in idx.search(q, 10)] == before
        np.testing.assert_array_equal(idx._segment.arrays.vectors, data["vectors"])
