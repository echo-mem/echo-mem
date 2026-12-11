"""Every table `erase()` deletes from must also be vacuumed.

`vacuum()` exists because Postgres does not zero a page on DELETE: the tuple
survives until VACUUM and is recoverable by anyone with the raw files. A
table that `erase()` deletes from and `vacuum()` skips is therefore logically
erased and physically present, which is the precise failure the function was
written to prevent.

That is not hypothetical. When migration 0039's `graph_edge` and `graph_node`
were added to `erase()`, this list did not follow them, and nothing noticed -
every erasure test asserts the row is gone, and the row IS gone. Only the
page it lived on is not.

So this reads both lists out of the source and compares them, rather than
restating either. A new DELETE added to `erase()` without a matching VACUUM
fails here, naming the table.
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "echo_memory" / "erasure.py"

# Tables erase() strips rather than deletes from: the row survives on purpose,
# so there is no tuple to reclaim and no reason to vacuum.
REDACTED_NOT_DELETED = {
    "public.fact_verification",
    "public.event_inbox",
    "public.eval_run",
    "public.read_event",
}


def _text() -> str:
    return SRC.read_text()


def _deleted_tables(text: str) -> set[str]:
    # Every DELETE in `erase()` now names an ordinary table in `public`. The
    # two AGE label tables used to be interpolated as {GRAPH}."FACT" and
    # "Node" and had to be matched separately; `erase()` holds no AGE
    # statement any more, so one pattern covers the whole list.
    body = text.split("def erase(", 1)[1].split("\ndef ", 1)[0]
    return set(re.findall(r"DELETE\s+FROM\s+(public\.[a-z_]+)", body, re.IGNORECASE))


def _vacuumed_tables(text: str) -> set[str]:
    body = text.split("def vacuum(", 1)[1].split("\ndef ", 1)[0]
    return set(re.findall(r'"(public\.[a-z_]+)"', body))


def test_the_parser_found_both_lists() -> None:
    """A regex that matches nothing would make every assertion below pass."""
    text = _text()
    deleted, vacuumed = _deleted_tables(text), _vacuumed_tables(text)
    assert len(deleted) >= 5, f"only parsed {deleted} from erase()"
    assert len(vacuumed) >= 7, f"only parsed {vacuumed} from vacuum()"


def test_every_deleted_table_is_vacuumed() -> None:
    text = _text()
    missing = sorted(_deleted_tables(text) - _vacuumed_tables(text) - REDACTED_NOT_DELETED)
    assert not missing, (
        f"erase() deletes from these and vacuum() does not reclaim them: {missing}. "
        "The rows are logically erased and physically recoverable from the raw files."
    )


def test_the_mirror_tables_are_named_explicitly() -> None:
    """Named rather than inferred, because this is the pair that was missed.

    They were a mirror of AGE when they were missed and they are the store
    itself now: `graph_edge.fact` is the only copy of the fact text and
    `graph_node.name` the only copy of the entity name. That makes the check
    stricter than it was, not looser - there is no label table left holding a
    second copy for an erasure to have reached instead.
    """
    vacuumed = _vacuumed_tables(_text())
    for table in ("public.graph_edge", "public.graph_node"):
        assert table in vacuumed, f"{table} holds fact text and must be vacuumed"
