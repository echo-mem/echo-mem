"""echo-memory index: build, inspect and prune Echo Index segments.

Echo Index is derived data. Postgres holds the facts; a segment is a
projection of one scope at one moment, and every failure mode it has resolves
to rebuilding it. That makes this command the whole of its operational
surface: there is no repair, no reindex-in-place, no consistency check that
can do anything a rebuild would not do better.

Why a command rather than a background job
------------------------------------------
Because the moment to rebuild is not a clock interval, it is a number: how
much of a scope's answer is coming from the delta instead of the segment. A
scope nobody writes to never needs rebuilding however old its segment is, and
a scope taking a bulk import wants rebuilding twice in a minute. `status`
reports that number so the decision can be made on evidence, and a scheduler
built on top of this command can use the same number rather than inventing a
second definition of stale.

Nothing here is destructive to memory. `collect` removes superseded segment
files and refuses to touch the live one; the worst outcome of running any of
these at the wrong moment is some wasted CPU.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

from echo_index.search import (
    DEFAULT_MAX_SCAN,
    ScopeIndex,
    collect,
    scope_dir,
)
from echo_memory.index import config as index_config
from echo_memory.index import maintain
from echo_memory.index.build import build_scope, scopes
from echo_memory.index.errors import EchoIndexError
from echo_memory.index.graph_build import build_graph_scope
from echo_memory.index.reader import delta_size

# The staleness rule lives in index/maintain.py, which is also what the write
# path consults. Two definitions of "stale" would let `index status` report a
# scope as healthy while the write path rebuilt it on every episode, or the
# reverse - and either way the operator's view and the system's behaviour
# would disagree with nothing to say which was right.
STALE_FRACTION = maintain.STALE_FRACTION


@dataclass(frozen=True, slots=True)
class ScopeStatus:
    group_id: str
    rows: int
    built: int | None
    generation: int | None
    additions: int
    suppressions: int
    bytes_on_disk: int

    @property
    def missing(self) -> bool:
        return self.generation is None

    @property
    def stale(self) -> bool:
        """Enough of the answer now comes from the delta to be worth a rebuild.

        Suppressions count double against the budget. An addition costs one
        extra row scored in SQL; a suppression means the segment is returning
        something retracted, and the only thing standing between that and a
        wrong answer is a second query running correctly every time.
        """
        if self.missing:
            return True
        return maintain.is_stale(self.rows, self.additions, self.suppressions)


def status(conn, root: Path, *, now: int | None = None) -> list[ScopeStatus]:
    """Every scope, whether it has a segment, and how far it has drifted."""
    now = int(time.time()) if now is None else now
    out = []
    for group_id, rows in scopes(conn):
        idx = ScopeIndex.open(root, group_id)
        if idx is None:
            out.append(ScopeStatus(group_id, rows, None, None, rows, 0, 0))
            continue
        try:
            built, generation = idx.watermark, idx.manifest.generation
            adds, sups = delta_size(conn, root, group_id, now=now)
            # scope_dir, not `(root / manifest.segment).parent` - the manifest
            # records a bare filename, so that expression resolves to the root
            # and silently globs nothing. It reported 0 bytes for every scope,
            # which reads as "no segment" on a status page rather than as a
            # broken size calculation.
            size = sum(
                p.stat().st_size
                for p in scope_dir(root, group_id).glob("seg-*.eix")
            )
        finally:
            idx.close()
        out.append(
            ScopeStatus(group_id, rows, built, generation, adds, sups, size)
        )
    return out


def build(
    conn,
    root: Path,
    group_ids: list[str] | None = None,
    *,
    only_stale: bool = False,
    failed: list[tuple[str, str]] | None = None,
) -> list[tuple[str, int, float]]:
    """Rebuild both structures for a scope. (group_id, rows, seconds) each.

    Vectors and the graph are built together and never separately. They are
    two projections of the same scope at the same moment, and a store holding
    a fresh vector segment beside a stale CSR answers a ranking from one
    instant and a traversal from another - which is not a state anybody could
    reason about, and not one `status` could describe in a single line.

    `only_stale` skips scopes whose segment still answers for itself, which is
    what makes this safe to run on a timer: over a quiet store it does
    nothing, so the cost of scheduling it too often is a few counting queries
    rather than a re-embedding of everything.
    """
    failed = [] if failed is None else failed
    if group_ids:
        wanted = list(group_ids)
    elif only_stale:
        wanted = [s.group_id for s in status(conn, root) if s.stale]
    else:
        wanted = [g for g, _ in scopes(conn)]

    built: list[tuple[str, int, float]] = []
    for group_id in wanted:
        start = time.perf_counter()
        try:
            manifest = build_scope(conn, root, group_id)
            # Graph second. A scope whose vectors built and whose graph did
            # not is the split state this command refuses, so a failure here
            # discards the pair rather than leaving half of it.
            build_graph_scope(conn, root, group_id)
        except EchoIndexError as e:
            # One scope's defect must not stop the others being indexed.
            #
            # The graph builder refuses a scope whose edges reach outside it,
            # on the grounds that a dangling or cross-scope endpoint is a
            # defect in the store rather than something an index should paper
            # over. That is right, and letting it abort the whole run is not:
            # a store with one bad scope out of fifty would get no index at
            # all, and the operator would read a stack trace rather than a
            # list of what worked.
            failed.append((group_id, str(e)))
            continue
        built.append((group_id, manifest.n, time.perf_counter() - start))
    return built


def render_status(rows: list[ScopeStatus], root: Path) -> str:
    """One line per scope, widest column first, totals at the end."""
    if not rows:
        return (
            f"no scopes hold embeddings yet.\nindex root: {root}\n"
        )
    width = max(len(r.group_id) for r in rows)
    out = [f"index root: {root}", ""]
    out.append(
        f"{'scope'.ljust(width)}  {'rows':>7}  {'gen':>4}  "
        f"{'+add':>5}  {'-sup':>5}  {'size':>8}  state"
    )
    now = int(time.time())
    for r in sorted(rows, key=lambda r: -r.rows):
        if r.missing:
            state, age = "not built", ""
        else:
            state = "stale" if r.stale else "ok"
            age = f"  built {_ago(now - (r.built or now))} ago"
        gen = "-" if r.generation is None else str(r.generation)
        out.append(
            f"{r.group_id.ljust(width)}  {r.rows:>7,}  {gen:>4}  "
            f"{r.additions:>5,}  {r.suppressions:>5,}  "
            f"{_bytes(r.bytes_on_disk):>8}  {state}{age}"
        )
    stale = sum(1 for r in rows if r.stale)
    out.append("")
    out.append(
        f"{len(rows)} scope(s), {sum(r.rows for r in rows):,} rows, "
        f"{_bytes(sum(r.bytes_on_disk for r in rows))} on disk, "
        f"{stale} needing a rebuild"
    )
    if not index_config.enabled():
        out.append("")
        out.append(
            "reads are NOT using this index: ECHO_MEMORY_INDEX is set to "
            f"{os.environ.get('ECHO_MEMORY_INDEX', '')!r}. Unset it to use "
            "the index, which is the default. Segments built while it is off "
            "are verifiable but inert, which is the intended way to check a "
            "build before trusting it."
        )
    over = [r for r in rows if r.rows > DEFAULT_MAX_SCAN]
    for r in over:
        out.append(
            f"warning: {r.group_id} holds {r.rows:,} rows, over the "
            f"{DEFAULT_MAX_SCAN:,} scan ceiling. The answer stays exact; the "
            "scan stops being free. Split the scope."
        )
    return "\n".join(out) + "\n"


def render_build(
    built: list[tuple[str, int, float]],
    failed: list[tuple[str, str]] | None = None,
) -> str:
    failed = failed or []
    if not built and not failed:
        return "nothing to build: every scope's segment still answers for itself.\n"
    out = []
    total_rows = 0
    total_s = 0.0
    for group_id, rows, seconds in built:
        out.append(f"built {group_id}: {rows:,} rows in {seconds * 1000:.0f}ms")
        total_rows += rows
        total_s += seconds
    out.append("")
    out.append(
        f"{len(built)} scope(s), {total_rows:,} rows, {total_s * 1000:.0f}ms total"
    )
    for group_id, why in failed:
        out.append("")
        out.append(f"REFUSED {group_id}")
        out.append(f"  {why}")
    if failed:
        out.append("")
        out.append(
            f"{len(failed)} scope(s) refused. Those scopes keep answering from "
            "the SQL path, which is correct and slower. The refusal is a data "
            "defect to fix, not an index to retune."
        )
    return "\n".join(out) + "\n"


def prune(root: Path, group_ids: list[str], *, keep: int = 1) -> list[str]:
    removed = []
    for group_id in group_ids:
        removed += [f"{group_id}: {name}" for name in collect(root, group_id, keep=keep)]
    return removed


def _bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "K", "M", "G"):
        if value < 1024 or unit == "G":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024.0
    return f"{value:.1f}G"


def _ago(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


__all__ = [
    "STALE_FRACTION",
    "ScopeStatus",
    "build",
    "prune",
    "render_build",
    "render_status",
    "status",
]
