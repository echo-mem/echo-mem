"""Keeping a segment current without anybody remembering to.

A derived index that nobody rebuilds decays into a slower version of the
thing it replaced: every write widens the delta, every read patches more of
its answer in SQL, and nothing ever errors. That is the shape of defect this
project keeps finding - a setting that says a feature is on while the derived
data it depends on is absent - so the index is not allowed to have it.

Drift, not age
--------------
The trigger is how far a scope has moved since its segment, as a fraction of
the segment's own size. Not an interval.

That distinction is borrowed from `bm25.refresh_if_due`, which learned it the
expensive way: a fixed rebuild interval cannot bound a proportional drift, so
a scope rebuilt at 500 facts went stale at 600 and was not rebuilt until
1,000, and the ranker was silently off for four fifths of the writes while
its setting said it was on. Shrinking the interval narrows that window
without closing it. A proportional trigger closes it.

A retraction counts double. An addition costs one extra row scored in SQL; a
suppression means the segment is actively returning a fact that has been
withdrawn, and the only thing between that and a wrong answer is the
suppression query running correctly every single time.

After the commit, never inside it
---------------------------------
`bm25.refresh_if_due` runs inside the write transaction, which is right for
it: it is arithmetic over rows, it is already holding the scope's lock, and a
rollback correctly discards it.

A segment rebuild cannot go there. It writes a file, and a file does not roll
back - an aborted transaction would leave a published segment describing facts
the database no longer has. It also takes tens of milliseconds, which is a
long time to hold a lock every writer needs.

So it runs after the episode is durable, and every failure here is swallowed.
A stale segment is not a wrong answer: reads stay correct through the delta,
they just do more of their work in SQL. Losing a write because an index
rebuild failed would be the much worse trade.

What this does NOT do
---------------------
It never creates a scope's first segment. Maintaining something an operator
chose is predictable; deciding on their behalf to spend six seconds
projecting a 132,000-row scope during somebody's `write_episode` is not.
`echo-memory index build` is that decision, and `index status` lists every
scope that has not had it made.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import time
from pathlib import Path
from typing import Final

from echo_index.format import FILE_MODE, secure_dir
from echo_index.search import ScopeIndex, scope_dir
from echo_memory.index import config
from echo_memory.index.build import build_scope
from echo_memory.index.errors import EchoIndexError
from echo_memory.index.graph_build import build_graph_scope
from echo_memory.index.reader import delta_size
from echo_memory.infra.logging import get_logger

_logger = get_logger(__name__)

# How far a scope may drift past its segment before it is rebuilt, as a
# fraction of the segment's size. Ten percent of a 1,000-fact scope is a
# rebuild every hundred writes, and a rebuild of that scope is ~50ms, so the
# amortised cost is well under a millisecond per write against a write path
# that measures ~29ms.
STALE_FRACTION: Final = float(
    os.environ.get("ECHO_MEMORY_INDEX_STALE_FRACTION", "0.10")
)

# Below this, proportion is the wrong instrument: ten percent of a 12-fact
# scope is one write, and rebuilding a 12-row segment on every write is pure
# overhead for a scan that costs microseconds either way.
MIN_REBUILD_DRIFT: Final = 8

# The largest scope a write will project from scratch.
#
# A rebuild is roughly 45 ms per thousand vectors, so this bounds the one-off
# cost of a scope's first segment at about a quarter of a second. That is a
# visible spike on a write path measuring 29 ms, and it happens once per
# scope ever - against a store that otherwise never gets an index at all,
# because "run `echo-memory index build`" is a step nobody takes.
#
# Above it, the first build stays an operator's decision. Spending six seconds
# projecting a 132,000-row scope inside somebody's write_episode is not a
# trade to make on their behalf, and `index status` lists every scope still
# waiting.
AUTO_BUILD_MAX: Final = int(
    os.environ.get("ECHO_MEMORY_INDEX_AUTO_BUILD_MAX", "5000")
)


def drift(additions: int, suppressions: int) -> int:
    """The weighted distance between a segment and the truth."""
    return additions + 2 * suppressions


def is_stale(rows: int, additions: int, suppressions: int) -> bool:
    moved = drift(additions, suppressions)
    return moved >= MIN_REBUILD_DRIFT and moved > int(rows * STALE_FRACTION)


def rebuild_if_due(conn, group_id: str, *, now: int | None = None) -> bool:
    """Rebuild this scope's segment if it has drifted. True if it rebuilt.

    Safe to call on every write. The check is two counting queries against
    indexed columns, and it returns False without doing anything when the
    index is switched off or the scope has no segment - which is every
    installation that has not opted in.
    """
    if not config.enabled():
        return False

    root = config.root()
    idx = ScopeIndex.open(root, group_id)
    if idx is None:
        # No segment yet. Build one if the scope is small enough that doing so
        # inside this write is a quarter second rather than a stall.
        size = _scope_size(conn, group_id)
        if size == 0 or size > AUTO_BUILD_MAX:
            return False
        if not _probe_free(scope_dir(root, group_id)):
            return False
        build_scope(conn, root, group_id)
        build_graph_scope(conn, root, group_id)
        _logger.info(
            "index_first_build", extra={"group_id": group_id, "rows": size},
        )
        return True
    try:
        rows = idx.n
    finally:
        idx.close()

    adds, sups = delta_size(conn, root, group_id, now=now or int(time.time()))
    if not is_stale(rows, adds, sups):
        return False

    # Probe, then release, then build. NOT a lock held across the build.
    #
    # Holding it deadlocks the process against itself: `publish` opens the
    # same lock file on a NEW descriptor and takes it blocking, and flock is
    # scoped to the open file description rather than to the process, so two
    # descriptions in one process conflict exactly as two processes would.
    # The first version of this function did hold it, and the test suite hung
    # rather than failed, which is the expensive way to learn that.
    #
    # The probe is only to avoid piling on. If another writer is already
    # rebuilding this scope, the work is being done and waiting to repeat it
    # would add its whole duration to this write for nothing. Releasing before
    # the build leaves a window where two writers both see it free and both
    # rebuild; `publish` serialises the actual swap, so the cost of that race
    # is one redundant projection and never a corrupt segment.
    if not _probe_free(scope_dir(root, group_id)):
        return False
    build_scope(conn, root, group_id)
    # The CSR moves with the segment. A traversal cannot be patched against a
    # newer database the way a ranking can, so a graph left behind here does
    # not degrade - it stops being used at all, silently, because
    # `fresh_as_of` starts returning False and every traversal falls back to
    # SQL. That is correct and it is also invisible, which is worse.
    build_graph_scope(conn, root, group_id)

    _logger.info(
        "index_rebuilt",
        extra={"group_id": group_id, "rows": rows, "additions": adds,
               "suppressions": sups},
    )
    return True


def _is_dimension_change(exc: Exception) -> bool:
    """Whether this refusal is `publish` declining a width change.

    Matched on the message because `echo_index.search` raises the base
    `StoreError` for it rather than a distinct type. That is fragile, and
    deliberately fragile in the safe direction: an unrecognised message
    re-raises and nothing is deleted, so the failure mode of this predicate
    going stale is a command that stops rather than one that destroys.

    `test_a_dimension_change_is_still_recognised` fails if the wording in
    `search.py` moves, which is the pairing that keeps it honest.
    """
    text = str(exc)
    return "dimensional" in text and "generation is" in text


def rebuild_after_reembed(conn, group_ids: list[str]) -> list[str]:
    """Rebuild the segment of every named scope that has one. Returns those.

    A re-embed - `echo-memory reindex`, or `echo-memory embedding` changing
    the model - UPDATEs `fact_embedding.embedding` in place. It moves no
    `t_valid` and no `t_invalid`, and those are the only two columns
    `delta_size` counts, so `drift` is 0, `is_stale` is False, and the segment
    goes on answering out of the vectors the operator just replaced.

    Measured before this existed, on a 12-fact scope: `reindex` reported 12
    updated, all 12 vectors in the table changed, `delta_size` returned (0, 0)
    and 12 of 12 vectors in the segment were still the old ones. The command
    whose entire purpose is that mixed vectors "quietly rank worse" left the
    thing that reads them holding exactly the vectors it replaced.

    Unconditional rather than drift-checked, because the drift counters are
    the precise thing that cannot see this.

    Not gated on `config.enabled()` either. A segment on disk is read the
    moment the flag is turned back on, so leaving a stale one behind because
    reads are currently switched off just moves the wrong answer into the
    future.

    The graph segment is deliberately NOT rebuilt. Re-embedding changes
    vectors, not adjacency, and `graph_epoch` is about topology: bumping it
    here would invalidate every CSR in the scope to fix a vector.
    """
    root = config.root()
    rebuilt: list[str] = []
    for group_id in group_ids:
        idx = ScopeIndex.open(root, group_id)
        if idx is None:
            continue
        try:
            rows = idx.n
        finally:
            idx.close()
        try:
            build_scope(conn, root, group_id)
        except EchoIndexError as e:
            # ONLY a dimension change may discard the scope. The first
            # version of this caught `EchoIndexError`, which
            # `index/errors.py` makes an alias of `StoreError` - the BASE of
            # everything this layer raises, `BuildError` included. So any
            # build failure at all was treated as a dimension change and
            # answered with `rmtree`.
            #
            # That was reachable by the ordinary path, not an exotic one.
            # `echo-memory embedding set` NULLs every vector, refills only
            # ACTIVE facts, and leaves retired ones NULL on purpose. The
            # build then raised `BuildError` on the first retired fact, this
            # clause read it as a dimension change, deleted the scope's
            # directory, rebuilt, raised again - now uncaught - and left the
            # operator with no segment, no Echo Graph CSR and a traceback,
            # after the transaction had already committed.
            #
            # A store with one superseded fact is enough, which is to say any
            # store that has used the feature this project is built around.
            if not _is_dimension_change(e):
                raise
            target = scope_dir(root, group_id)
            if target.exists():
                shutil.rmtree(target)
            build_scope(conn, root, group_id)
        rebuilt.append(group_id)
        _logger.info(
            "index_rebuilt_after_reembed",
            extra={"group_id": group_id, "rows": rows},
        )
    return rebuilt


def _scope_size(conn, group_id: str) -> int:
    """How many embeddings this scope holds.

    One indexed count against `fact_embedding`, which has an index on
    group_id. Asked only when there is no segment, so it is not on the hot
    path of a store that already has one.
    """
    row = conn.execute(
        "SELECT count(*) FROM public.fact_embedding WHERE group_id = %s",
        (group_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def discard_quietly(group_id: str) -> bool:
    """Remove a scope's segment and CSR because they are known to be wrong.

    For the one change the delta cannot patch. A segment records each fact's
    valid window as it stood at the build, and `reader` reconciles it against
    later writes by transaction time: facts created since, facts expired
    since. A write that SHORTENS the window of a fact that was already
    retired moves neither - the fact was created before the build and
    stopped being asserted before the build - so no delta finds it, and an
    `as_of` read inside the part of the window that no longer exists would
    go on returning the fact from the segment until something unrelated
    rebuilt it. `write_episode` does that when a value arrives in the middle
    of a single-valued relation's recorded history.

    Discarded rather than patched, which is the choice `erasure` makes for
    the same reason: the case is rare, and with no segment a read takes the
    SQL path, which is always right. The caller's `rebuild_if_due_quietly`
    then builds a fresh one when the scope is small enough to.

    "Small enough" is AUTO_BUILD_MAX, and above it nothing rebuilds: the
    scope stays on the SQL path, correct and slower, until somebody runs
    `echo-memory index build`. So this is logged as a WARNING and not as
    information. It is the only thing that says a scope which had an index a
    moment ago no longer does, and `echo-memory index status` is where an
    operator then finds it: a scope with no segment is listed `not built`
    and counted as needing a rebuild.

    This is NOT a reaction to a failed build. A rebuild that fails leaves
    its segment alone, and must: that was #244. Here nothing has failed; the
    caller knows the segment no longer describes the store.

    Never raises. True if something was removed.
    """
    try:
        target = scope_dir(config.root(), group_id)
        if not target.exists():
            return False
        shutil.rmtree(target)
        _logger.warning(
            "index_discarded",
            extra={
                "group_id": group_id,
                "reason": "a retired fact's valid window was shortened",
                "auto_rebuild_up_to_rows": AUTO_BUILD_MAX,
                "otherwise": "echo-memory index build",
            },
        )
        return True
    except OSError:
        # Left in place, it answers wrongly for one window of one fact's
        # history, and the log line is the record that it needs rebuilding
        # by hand: `echo-memory index build`.
        _logger.exception("index_discard_failed", extra={"group_id": group_id})
        return False


def rebuild_if_due_quietly(conn, group_id: str) -> bool:
    """`rebuild_if_due`, with every failure swallowed.

    This is what the write path calls. The episode is already committed by the
    time it runs, and nothing about keeping an index current is worth making a
    durable write look failed: a store mid-migration, a full disk, a
    read-only index root, an embedder that changed dimension - each of them
    leaves a stale segment, and a stale segment still answers correctly
    through the delta.
    """
    try:
        return rebuild_if_due(conn, group_id)
    except Exception:
        _logger.debug("index_rebuild_failed", exc_info=True)
        return False


def _probe_free(d: Path) -> bool:
    """Whether nobody else is publishing this scope right now.

    Takes the lock non-blocking and releases it immediately. The answer is
    stale the moment it is returned, which is fine - see the caller for why a
    lost race costs one redundant rebuild and nothing else. What it must NOT
    do is hold the lock, because `publish` takes the same one blocking on its
    own descriptor and flock does not recurse within a process.
    """
    secure_dir(d)
    fd = os.open(d / ".publish.lock", os.O_CREAT | os.O_RDWR, FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


__all__ = [
    "MIN_REBUILD_DRIFT",
    "STALE_FRACTION",
    "drift",
    "is_stale",
    "rebuild_if_due",
    "rebuild_if_due_quietly",
]
