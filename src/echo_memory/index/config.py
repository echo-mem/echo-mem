"""Where Echo Index lives on disk, and whether it is being read.

Two settings, both off-by-default, because this layer replaces the one piece
of the read path every query depends on. Switching storage engines under a
running store is the sort of change that should be a decision somebody made,
not a default somebody inherited.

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
    """Whether reads consult Echo Index at all.

    Off unless explicitly set. A store with segments built and the flag off is
    a valid, useful state: it is how you verify a build is correct against
    production traffic before trusting it, by comparing rather than switching.
    """
    return os.environ.get("ECHO_MEMORY_INDEX", "").strip().lower() in _TRUE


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
