"""A database installed from the baseline and one migrated through the chain
must be the same database.

`init-db` picks between two entry points: `migrations/baseline.sql` for an
empty database, the 0001..head chain for one that already has our tables. The
baseline is generated from the chain, so the two agree on the day it is
generated and drift silently afterwards - a migration lands, nobody
regenerates, and from then on a fresh install differs from an upgraded one in
a way nothing reports. Deployments that upgraded are fine and new customers
have a schema that is subtly not the schema the code was written against.

So this builds a database each way, in one run, and compares them object by
object: tables, columns and their types, nullability, defaults, indexes,
constraints and sequences. It is the only thing standing between the two
paths, which is why it compares everything rather than a sample.

Both databases are scratch databases created and dropped here. Neither is the
one the rest of the suite uses, because this test needs to control what is in
them from empty.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest

from echo_memory.cli.initdb import _config, baseline_sql, head_revision

CHAIN_DB = "echo_memory_install_chain"
BASELINE_DB = "echo_memory_install_baseline"


def _url(database: str) -> str:
    parts = urlparse(os.environ["ECHO_MEMORY_DATABASE_URL"])
    return urlunparse(parts._replace(path=f"/{database}"))


def _recreate(name: str) -> None:
    with psycopg.connect(_url("postgres"), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')


def _drop(name: str) -> None:
    with psycopg.connect(_url("postgres"), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


# The questions. Each returns rows that are compared as a set of tuples, so a
# difference names the object rather than printing two schemas and leaving the
# reader to diff them.
#
# `pg_catalog` and `information_schema` are excluded by asking only about
# `public`, which is where every object this project creates lives.
QUESTIONS = {
    "tables": """
        SELECT table_name
          FROM information_schema.tables
         WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
         ORDER BY 1
    """,
    "columns": """
        SELECT table_name, column_name, data_type, is_nullable,
               coalesce(column_default, ''), coalesce(character_maximum_length, -1),
               coalesce(numeric_precision, -1), udt_name
          FROM information_schema.columns
         WHERE table_schema = 'public'
         ORDER BY 1, 2
    """,
    "indexes": """
        SELECT tablename, indexname, indexdef
          FROM pg_indexes
         WHERE schemaname = 'public'
         ORDER BY 1, 2
    """,
    "constraints": """
        SELECT c.conrelid::regclass::text, c.conname, pg_get_constraintdef(c.oid)
          FROM pg_constraint c
          JOIN pg_namespace n ON n.oid = c.connamespace
         WHERE n.nspname = 'public'
         ORDER BY 1, 2
    """,
    "sequences": """
        SELECT sequence_name, data_type, start_value, increment
          FROM information_schema.sequences
         WHERE sequence_schema = 'public'
         ORDER BY 1
    """,
    "extensions": """
        SELECT extname FROM pg_extension ORDER BY 1
    """,
    "schemas": """
        SELECT nspname
          FROM pg_namespace
         WHERE nspname NOT LIKE 'pg_%' AND nspname <> 'information_schema'
         ORDER BY 1
    """,
}


def _describe(url: str) -> dict[str, set[tuple]]:
    out: dict[str, set[tuple]] = {}
    with psycopg.connect(url) as conn:
        for name, sql in QUESTIONS.items():
            out[name] = {tuple(str(v) for v in row) for row in conn.execute(sql).fetchall()}
    return out


@pytest.fixture(scope="module")
def two_installs():
    """One database built each way, dropped afterwards whatever happens."""
    _recreate(CHAIN_DB)
    _recreate(BASELINE_DB)
    try:
        from alembic import command

        command.upgrade(_config(_url(CHAIN_DB)), "head")

        with psycopg.connect(_url(BASELINE_DB)) as conn:
            with conn.cursor() as cur:
                cur.execute(baseline_sql())
                cur.execute(
                    "INSERT INTO public.alembic_version (version_num) VALUES (%s)",
                    (head_revision(),),
                )
            conn.commit()

        chain, baseline = _describe(_url(CHAIN_DB)), _describe(_url(BASELINE_DB))
        # Two empty databases compare equal, and a comparison that passes
        # because neither path ran is the exact shape of vacuous test this
        # project has shipped before. Both sides have to be real first.
        for name, described in (("chain", chain), ("baseline", baseline)):
            assert len(described["tables"]) > 20, (
                f"the {name} install produced {len(described['tables'])} tables; "
                f"it did not run, so comparing the two proves nothing"
            )
            assert ("graph_edge",) in described["tables"], (
                f"the {name} install has no graph_edge table"
            )
        yield chain, baseline
    finally:
        _drop(CHAIN_DB)
        _drop(BASELINE_DB)


@pytest.mark.parametrize("question", sorted(QUESTIONS))
def test_the_two_paths_produce_the_same_objects(two_installs, question):
    """One assertion per kind of object, so a failure says which kind."""
    chain, baseline = two_installs
    only_chain = sorted(chain[question] - baseline[question])
    only_baseline = sorted(baseline[question] - chain[question])
    assert not only_chain and not only_baseline, (
        f"the two install paths disagree about {question}.\n\n"
        f"only after the migration chain ({len(only_chain)}):\n  "
        + "\n  ".join(str(r) for r in only_chain[:20])
        + f"\n\nonly after baseline.sql ({len(only_baseline)}):\n  "
        + "\n  ".join(str(r) for r in only_baseline[:20])
        + "\n\nIf you changed a migration, regenerate the baseline:\n"
        "  python -m echo_memory.migrations.regenerate_baseline"
    )


def test_both_paths_stamp_the_same_revision(two_installs):
    """A fresh install that is stamped short re-runs a migration it already has.

    Checked separately from the schema comparison because `alembic_version` is
    a table in both and its CONTENTS are what differ when this is wrong.
    """
    with psycopg.connect(_url(CHAIN_DB)) as a, psycopg.connect(_url(BASELINE_DB)) as b:
        chain = a.execute("SELECT version_num FROM public.alembic_version").fetchall()
        baseline = b.execute("SELECT version_num FROM public.alembic_version").fetchall()
    assert chain == baseline == [(head_revision(),)]


def test_the_baseline_never_mentions_the_extension_it_exists_to_avoid(two_installs):
    """The whole point, asserted as an absence.

    A baseline that creates AGE would pass every comparison above against a
    chain-built database and still fail on RDS, which is the only place the
    difference matters. So this reads the file rather than the database.
    """
    sql = baseline_sql().lower()
    statements = [
        line for line in sql.split("\n")
        if not line.lstrip().startswith("--")
    ]
    body = "\n".join(statements)
    for forbidden in ("create extension age", "ag_catalog", "agtype", "graphid",
                      'create schema echo_memory', '"fact"', '"node"'):
        assert forbidden not in body, (
            f"baseline.sql contains {forbidden!r}, so a fresh install would "
            f"need Apache AGE after all"
        )

# --------------------------------------------------------------------------
# Which path `init-db` actually takes
# --------------------------------------------------------------------------
#
# The comparison above proves the two paths agree. It says nothing about
# whether `upgrade()` picks the right one, which is the part a user meets.

ROUTING_DB = "echo_memory_install_routing"


def test_an_empty_database_takes_the_baseline(monkeypatch):
    """And it must not run a single migration to do it.

    The chain is what needs Apache AGE. A fresh install that quietly fell
    back to it would work on the developer's machine, where the image has
    the extension, and fail on the customer's managed Postgres - which is
    the one place the difference matters and the one place this is not run.
    """
    from alembic import command

    from echo_memory.cli import initdb

    ran: list[str] = []
    monkeypatch.setattr(
        command, "upgrade", lambda *a, **k: ran.append("chain"),
    )
    _recreate(ROUTING_DB)
    try:
        initdb.upgrade(_url(ROUTING_DB))
        assert not ran, "an empty database was sent through the migration chain"
        with psycopg.connect(_url(ROUTING_DB)) as conn:
            tables = conn.execute(
                """SELECT count(*) FROM information_schema.tables
                    WHERE table_schema = 'public'"""
            ).fetchone()[0]
            stamped = conn.execute(
                "SELECT version_num FROM public.alembic_version"
            ).fetchone()
        assert tables > 20, f"the baseline installed {tables} tables"
        assert stamped == (head_revision(),), (
            f"stamped {stamped} rather than the chain's head; the next "
            f"init-db would re-run a migration this schema already has"
        )
    finally:
        _drop(ROUTING_DB)


def test_a_database_with_our_tables_takes_the_chain(monkeypatch):
    """The other half. An upgrade must never run the baseline over the top."""
    from alembic import command

    from echo_memory.cli import initdb

    ran: list[str] = []
    monkeypatch.setattr(command, "upgrade", lambda *a, **k: ran.append("chain"))
    monkeypatch.setattr(
        initdb, "install_baseline",
        lambda url: pytest.fail("the baseline ran over an existing schema"),
    )
    _recreate(ROUTING_DB)
    try:
        with psycopg.connect(_url(ROUTING_DB)) as conn:
            conn.execute("CREATE TABLE public.graph_edge (edge_id bigint)")
            conn.commit()
        initdb.upgrade(_url(ROUTING_DB))
        assert ran == ["chain"]
    finally:
        _drop(ROUTING_DB)


def test_an_explicit_revision_always_takes_the_chain(monkeypatch):
    """Asking for a point in the history is asking for the history.

    `init-db --revision 0012` on an empty database means "build me a store at
    0012", and the baseline can only ever produce head.
    """
    from alembic import command

    from echo_memory.cli import initdb

    ran: list[str] = []
    monkeypatch.setattr(command, "upgrade", lambda *a, **k: ran.append("chain"))
    monkeypatch.setattr(
        initdb, "install_baseline",
        lambda url: pytest.fail("an explicit revision was answered with the baseline"),
    )
    _recreate(ROUTING_DB)
    try:
        initdb.upgrade(_url(ROUTING_DB), "0012")
        assert ran == ["chain"]
    finally:
        _drop(ROUTING_DB)
