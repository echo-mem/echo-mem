"""One counter per scope, bumped whenever its graph changes.

Echo Graph cannot patch a stale CSR the way Echo Index patches a stale
ranking. One edge added since the build can join two components, and no
post-filter invents a path that was not there - so the reader needs an exact
answer to "has anything changed since the build", not a cheap approximation
of one.

This module is what is left of `graph/mirror.py`, which copied AGE's label
tables into `graph_node` and `graph_edge` on every write. The writers now
write those tables directly, so there is nothing to mirror and the name
would have been a lie. The counter survives the move unchanged, because what
it describes - the tables - is the same.
"""

from __future__ import annotations

_BUMP_EPOCH = """
INSERT INTO public.group_state (group_id, graph_epoch)
VALUES (%s, 1)
ON CONFLICT (group_id) DO UPDATE
    SET graph_epoch = group_state.graph_epoch + 1
RETURNING graph_epoch
"""


def bump_epoch(conn, group_id: str) -> int:
    """Record that this scope's graph has moved.

    Echo Graph cannot patch a stale CSR the way Echo Index patches a stale
    ranking - one edge added since the build can join two components, and no
    post-filter invents a path. So the reader needs an exact answer to "has
    anything changed since the build", and this is it.

    It used to live inside `mirror.reconcile`, which every change to
    `graph_node` and `graph_edge` passed through, so a writer could not
    forget it. The writers now write those tables directly and each one calls
    this itself, which is strictly weaker: a writer added later has to know
    this exists. `tests/integration/test_every_graph_writer_bumps_the_epoch.py`
    is what replaces the structural guarantee - it drives every command that
    changes the graph and fails when one leaves the epoch where it was.

    Deliberately NOT `write_episode_count`, which already exists and already
    counts: it counts `write_episode` alone, so a merge or a reattribution
    would leave the epoch unchanged and a stale CSR testing fresh. A structure
    that is never used is a missed optimisation; one that is used while stale
    is a wrong answer.
    """
    row = conn.execute(_BUMP_EPOCH, (group_id,)).fetchone()
    return int(row[0])


def current_epoch(conn, group_id: str) -> int:
    """This scope's epoch, or 0 for a scope nothing has written."""
    row = conn.execute(
        "SELECT graph_epoch FROM public.group_state WHERE group_id = %s", (group_id,)
    ).fetchone()
    return int(row[0]) if row else 0


__all__ = ["bump_epoch", "current_epoch"]
