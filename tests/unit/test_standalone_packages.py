"""The storage libraries must not depend on the thing they store.

Echo Index and Echo Graph are meant to be lifted out of this repository and
used by anyone, as a replacement for pgvector, for Apache AGE, or for whatever
else a project is stuck with. That claim is only true while it is enforced:
one `from echo_memory...` import added in a hurry makes the package
un-liftable, and nothing else in the suite would notice, because inside this
repository the import resolves perfectly.

So this is not a style check. It is the test that keeps a shipping promise
true, and it fails on the import rather than on the eventual packaging.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

# Packages that must stand alone, in dependency order. Each may import the
# ones before it and nothing else from this repository.
STANDALONE = ["echo_segment", "echo_index", "echo_graph"]

SRC = Path(__file__).resolve().parents[2] / "src"


def _modules(package: str) -> list[Path]:
    found = sorted((SRC / package).rglob("*.py"))
    assert found, f"{package} has no modules; the path is wrong, not the package"
    return found


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        # `node.level == 0` excludes relative imports, which cannot leave the
        # package and so can never break the boundary this file guards.
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


@pytest.mark.parametrize("package", STANDALONE)
def test_no_module_imports_echo_memory(package: str) -> None:
    offenders = {
        str(p.relative_to(SRC)): sorted(r for r in _imported_roots(p) if r == "echo_memory")
        for p in _modules(package)
    }
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, (
        f"{package} must not import echo_memory, or it cannot be published on its own: "
        f"{offenders}"
    )


@pytest.mark.parametrize("package", STANDALONE)
def test_no_module_imports_a_database_driver(package: str) -> None:
    """A storage format does not get to choose the caller's database."""
    banned = {"psycopg", "psycopg2", "sqlalchemy", "alembic", "pgvector"}
    offenders = {
        str(p.relative_to(SRC)): sorted(_imported_roots(p) & banned) for p in _modules(package)
    }
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, (
        f"{package} takes rows from a caller and must not reach a database itself: {offenders}"
    )


@pytest.mark.parametrize("package", STANDALONE)
def test_every_third_party_import_is_declared(package: str) -> None:
    """Imported and undeclared is the bug this catches.

    `numpy` was imported by the index and absent from `dependencies`; it
    happened to be installed because `sentence-transformers` pulls it in. That
    works until somebody installs the storage library on its own, which is the
    entire point of these packages.
    """
    stdlib = set(__import__("sys").stdlib_module_names)
    pyproject = (SRC.parent / "pyproject.toml").read_text()
    local = {"echo_segment", "echo_index", "echo_graph", "echo_memory"}

    undeclared: dict[str, list[str]] = {}
    for p in _modules(package):
        missing = sorted(
            r
            for r in _imported_roots(p)
            if r not in stdlib and r not in local and f'"{r}' not in pyproject
        )
        if missing:
            undeclared[str(p.relative_to(SRC))] = missing
    assert not undeclared, (
        f"{package} imports packages that pyproject.toml does not declare, so a standalone "
        f"install would fail at import: {undeclared}"
    )
