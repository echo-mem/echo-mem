"""Transaction-scoped things must be inside a transaction.

Three separate primitives in this codebase do nothing at all outside one,
and all three were found wrong on the same afternoon:

  - `bump_epoch` beside the write it announces,
  - `pg_advisory_xact_lock`,
  - `SELECT ... FOR UPDATE`.

`infra/db.connect` opens every connection with `autocommit=True`, so each is
acquired and released by its own statement unless a caller opened a
transaction. None of them raises, none logs, and the code reads exactly as
it would if it worked.

## The epoch, which is the one that returns a wrong answer

`infra/db.connect` opens every connection with `autocommit=True`. A function
that changes `graph_node` or `graph_edge` and then calls `bump_epoch` outside
a transaction has two commits, and an interruption between them leaves the
store changed and the epoch where it was. A reader then holds a CSR that
answers `matches_source` yes over a graph that has moved, and the traversal
returns an answer from a structure the store no longer agrees with. That is
a wrong answer rather than a slow one, which is the whole reason the epoch
exists.

It used to be impossible to get wrong. Every writer went through
`mirror.reconcile`, which did the writes and the bump in one call, so a
caller could not separate them. The writers write the tables directly now
and call `bump_epoch` themselves - strictly weaker, and already wrong in
five places when this was written.

`test_every_graph_writer_bumps_the_epoch.py` checks that a bump HAPPENS.
This checks that it happens in the same transaction as the write, which that
file cannot see: both orderings leave the same end state once the command
returns.

This is a source check rather than a runtime one because the failure needs a
process to die at a specific instant. Reading is the cheaper oracle, and the
thing being read - whether a `with conn.transaction():` encloses the call -
is a syntactic property, so an AST answers it exactly.
"""

from __future__ import annotations

import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parents[2] / "src" / "echo_memory"

#: Call sites that are deliberately outside a transaction, each with the
#: reason. A total mapping: a new bare bump fails, AND an entry that no
#: longer describes a real call site fails, so this cannot rot into a list of
#: exceptions that used to be needed.
DELIBERATE: dict[tuple[str, str], str] = {
    # Helpers whose CALLER holds the transaction. A single-file AST cannot
    # see that, so each is listed - and each calls
    # `graphlock.require_transaction` first, so the claim is enforced at
    # runtime rather than asserted here. That is the stronger half: this
    # entry says "checked elsewhere", not "trusted".
    ("attestation.py", "attest"): "require_transaction; callers: write_episode, backfill",
    ("trust/vattest.py", "attest"): "require_transaction; caller: verify.record",
    ("cli/merge.py", "_identity"): "require_transaction; caller: merge",
    # These two ARE the check. `graph_write_gate` raises when no transaction
    # is open and has since two silent no-ops; `graph_gate.enter` is the same
    # lock as a statement, for `write_episode`, which holds the transaction.
    ("infra/graphlock.py", "graph_write_gate"): "raises when no transaction is open",
    ("infra/graph_gate.py", "enter"): "called only from write_episode's transaction",
}


#: Things that are silently inert outside a transaction, as they appear in
#: the source. A call name for the AST pass, a substring for the SQL pass.
INERT_CALLS = ("bump_epoch",)
INERT_SQL = ("pg_advisory_xact_lock", "FOR UPDATE")


def _bumps_outside_a_transaction(path: pathlib.Path) -> list[tuple[str, int]]:
    """Every transaction-scoped call with no `with conn.transaction():` above."""
    tree = ast.parse(path.read_text())
    found: list[tuple[str, int]] = []

    class Walker(ast.NodeVisitor):
        def __init__(self) -> None:
            self.depth = 0
            self.func = "<module>"

        def visit_With(self, node: ast.With) -> None:
            opens = any(
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Attribute)
                and item.context_expr.func.attr == "transaction"
                for item in node.items
            )
            self.depth += 1 if opens else 0
            self.generic_visit(node)
            self.depth -= 1 if opens else 0

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            outer, self.func = self.func, node.name
            self.generic_visit(node)
            self.func = outer

        def visit_Call(self, node: ast.Call) -> None:
            inert = (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in INERT_CALLS
            ) or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and any(s in node.args[0].value for s in INERT_SQL)
            )
            if inert and self.depth == 0:
                found.append((self.func, node.lineno))
            self.generic_visit(node)

    Walker().visit(tree)
    return found


def _files() -> list[pathlib.Path]:
    return [
        p for p in sorted(SRC.rglob("*.py"))
        if "migrations" not in p.parts and p.name != "epoch.py"
    ]


def test_the_scan_finds_the_call_sites_it_is_meant_to_check():
    """A walker that found no bumps at all would make the test below pass by
    doing nothing."""
    total = sum(
        len([
            n for n in ast.walk(ast.parse(p.read_text()))
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "bump_epoch"
        ])
        for p in _files()
    )
    assert total >= 6, f"only {total} bump_epoch call sites found"
    sql = sum(
        p.read_text().count(s) for p in _files() for s in INERT_SQL
    )
    assert sql >= 4, f"only {sql} transaction-scoped SQL sites found"


def test_every_bump_is_inside_its_writes_transaction():
    offenders = []
    for path in _files():
        rel = str(path.relative_to(SRC))
        for func, line in _bumps_outside_a_transaction(path):
            if (rel, func) in DELIBERATE:
                continue
            offenders.append(f"{rel}:{line} in {func}()")
    assert not offenders, (
        "these use something transaction-scoped - an epoch bump beside its "
        "write, an advisory lock, or FOR UPDATE - with no transaction open, "
        "so it is acquired and released by its own statement and does "
        "nothing:\n  " + "\n  ".join(offenders)
    )


def test_no_deliberate_entry_describes_a_call_site_that_is_gone():
    present = {
        (str(p.relative_to(SRC)), func)
        for p in _files()
        for func, _ in _bumps_outside_a_transaction(p)
    }
    stale = sorted(f"{f} in {fn}()" for (f, fn) in DELIBERATE if (f, fn) not in present)
    assert not stale, "DELIBERATE names call sites that no longer exist:\n  " + "\n  ".join(stale)
