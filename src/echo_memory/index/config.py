"""Where Echo Index lives on disk, and whether it is being read.

One toggle and one path. The toggle was off by default for as long as this
layer was not faster end to end than the one it replaces; 0.7.0 made it
faster and the default followed the measurement, which is the only thing that
should move it. `enabled()` carries the numbers.

The fallback is total and silent by design: with no segment for a scope, or
with the flag off, reads go to the SQL path exactly as they did before. That
is what makes the rollout reversible at any point - including after a build,
since a segment nobody reads costs a few megabytes and nothing else.
"""

from __future__ import annotations

import os
from pathlib import Path

_TRUE = ("1", "true", "yes", "on")


def enabled() -> bool:
    """Whether reads consult Echo Index at all. On unless switched off.

    It was off by default while it was slower than the path it replaces: the
    search was 0.023 ms but reconciling the segment against later writes cost
    1.461 ms, so end to end it was a wash. Migration 0040 indexed the two
    columns that reconciliation asks about, the query vector stopped being
    sent to the server, and the two staleness queries became one round trip.
    Measured on the author's store it is now 2.6 to 3.5x faster than the SQL
    path with identical results over 150 queries, so the default follows the
    measurement.

    `ECHO_MEMORY_INDEX=0` switches it off, and that remains a complete
    fallback rather than a degraded mode: reads go down the pgvector path
    exactly as before, and a scope with no segment already does.
    """
    raw = os.environ.get("ECHO_MEMORY_INDEX", "").strip().lower()
    if not raw:
        return True
    return raw in _TRUE


def root() -> Path:
    """The directory holding every scope's segments.

    Defaults under the user's state directory rather than beside the code,
    because segments are machine-local derived data whose size tracks the
    store. An editable checkout is the wrong place for something that grows,
    and a repository is the wrong place for something regenerable - this
    project has already shipped a stale `writer_version` from exactly that
    kind of confusion between what is code and what is state.
    """
    explicit = os.environ.get("ECHO_MEMORY_INDEX_ROOT", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_STATE_HOME", "").strip()
    if base:
        return Path(base).expanduser() / "echo-memory" / "index"
    return Path.home() / ".local" / "state" / "echo-memory" / "index"


__all__ = ["enabled", "root"]
