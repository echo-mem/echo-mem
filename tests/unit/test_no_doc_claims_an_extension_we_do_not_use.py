"""Prose must not name a Postgres extension this engine no longer requires.

This is the guard shape that was missing the last two times. `echo-mem`'s
licence guards all passed while the README sold BSL terms for eight days
after the Apache relicence, and the pricing guard passed while the README
said $99 after the move to $149. Both guards asserted that a CORRECTION
existed somewhere in the file. Neither could see the stale sentence sitting
three paragraphs above it, because a claim being wrong is not the absence of
a right claim - it is the presence of a wrong one.

So this asserts an absence, which is the only form that catches prose going
stale: once the engine stops requiring an extension, no document may still
tell a reader to install it.

The truth is taken from the code rather than from a list here. An extension
is REQUIRED if `infra/db.configure_connection` loads it or the engine's own
SQL names its types or operators; `pgvector` qualifies today and Apache AGE
does not, which is what makes "Postgres with pgvector" the honest sentence
and "Postgres with pgvector and Apache AGE" a sales claim nobody can run.

Past tense is allowed and is the point. A project that removed something
should be able to say it removed it, so a sentence is an offender only when
it reads as a present requirement.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: Prose a user acts on. Not `docs/` design notes, which argue about what to
#: do and must be free to discuss an extension by name, and not CHANGELOG.md,
#: which is a record of what was true when.
USER_FACING = ("README.md",)

#: Extensions this engine no longer requires, with the release that removed
#: each. The value is unused by the assertion and exists so an entry carries
#: its own provenance.
REMOVED = {"apache age": "0.7.0", "age extension": "0.7.0"}

#: Wording that reads as history rather than as a requirement.
PAST_TENSE = re.compile(
    r"\b(dropped|removed|used to|no longer|was|were|until|formerly|previously|"
    r"replaced|instead of|rather than|stopped)\b",
    re.IGNORECASE,
)


def _sentences(text: str) -> list[str]:
    """Paragraph-ish units. A claim and its qualifier can straddle a line
    break in wrapped Markdown, so splitting on newlines would report a
    sentence whose past-tense marker sits on the next line."""
    return [p.replace("\n", " ") for p in re.split(r"\n\s*\n", text)]


def _executed_sql(path: Path) -> list[str]:
    """Every string literal this module hands to a database, prose excluded.

    Searching the file text was the first attempt and it failed on the first
    run: `db.py`'s docstring explains that it USED to run `LOAD 'age'`, and a
    substring search cannot tell an explanation from a statement. That is the
    same mistake this whole file exists to catch, one level up, so it reads
    the AST instead.
    """
    import ast

    out: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr not in {"execute", "executemany"}:
                continue
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    out.append(arg.value)
    return out


def test_the_guard_knows_what_the_engine_still_requires():
    """pgvector IS still required, so a guard that flagged every extension
    name would be wrong, and one whose REMOVED list were empty would pass by
    checking nothing."""
    db = ROOT / "src" / "echo_memory" / "infra" / "db.py"
    assert "register_vector" in db.read_text(), (
        "pgvector is no longer wired in; update this guard"
    )
    executed = _executed_sql(db)
    assert not any("age" in s.lower() for s in executed), (
        f"AGE is still loaded at runtime: {[s for s in executed if 'age' in s.lower()]}"
    )
    assert any("hnsw" in s.lower() for s in executed), (
        "no HNSW settings found; the AST scan is not seeing this file's SQL"
    )
    assert REMOVED, "nothing is listed as removed, so the test below checks nothing"


def test_no_user_facing_doc_requires_a_removed_extension():
    offenders = []
    for name in USER_FACING:
        path = ROOT / name
        for para in _sentences(path.read_text()):
            lowered = para.lower()
            for extension in REMOVED:
                if extension in lowered and not PAST_TENSE.search(para):
                    offenders.append(f"{name}: {para.strip()[:140]}")
    assert not offenders, (
        "these read as a present requirement for an extension this engine no "
        "longer uses, so a reader would install it for nothing:\n  "
        + "\n  ".join(offenders)
    )
