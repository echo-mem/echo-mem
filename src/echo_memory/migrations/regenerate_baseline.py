"""Rebuild `baseline.sql` from the migration chain, so the two cannot drift.

    python -m echo_memory.migrations.regenerate_baseline

Builds a scratch database, runs the chain to head against it, dumps the
schema and writes it here. It needs a server with Apache AGE, because the
chain's first migration creates the extension - which is the whole reason
`baseline.sql` exists for everybody else.

The point of generating rather than hand writing is that a schema a person
maintains beside a chain of 47 migrations diverges from it, quietly, and the
divergence is discovered by a fresh install behaving differently from an
upgraded one. `test_the_two_install_paths_agree` is the guard; this is how
you satisfy it after changing a migration.

`pg_dump` has to be on PATH and must be at least the server's major version.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

HERE = Path(__file__).resolve().parent
BASELINE = HERE / "baseline.sql"
SCRATCH = "echo_memory_baseline_regen"

HEADER = '''--
-- Echo Memory: the whole schema, for a database that has none.
--
-- This is the FRESH INSTALL path and the only one that does not need Apache
-- AGE. Migration 0001 opens with `CREATE EXTENSION age`, so a chain that
-- starts at 0001 cannot run on a server without it - which is every managed
-- Postgres but Azure Flexible Server and Alibaba ApsaraDB. The chain is kept
-- for the deployments already part way along it; a database with no
-- `alembic_version` and no tables of ours gets this file instead and is then
-- stamped at the chain's head.
--
-- GENERATED, not hand written: `pg_dump --schema-only` of a database built by
-- running the chain to head, with the empty `ag_catalog` schema removed.
-- `tests/integration/test_the_two_install_paths_agree.py` builds a database
-- each way and compares every table, column, index, constraint, sequence and
-- default. Edit a migration and that test tells you this file is stale; edit
-- this file by hand and it tells you the same thing.
--
-- Regenerate with `python -m echo_memory.migrations.regenerate_baseline`.
--

'''


#: Session knobs `pg_dump` sets so that ITS OWN session cannot be interrupted
#: while dumping. None of them is part of a schema, and applying a schema is
#: not dumping one, so all four are dropped rather than carried.
#:
#: `transaction_timeout` is why this exists rather than being a tidy-up.
#: It arrived in PostgreSQL 17, and a dump taken with pg_dump 17 opens by
#: setting it. Fed to a PostgreSQL 16 server - this project's own image is
#: `pgvector/pgvector:pg16` - that line raises `unrecognized configuration
#: parameter` on statement one, and the whole fresh-install path fails before
#: a single table is created. The file that exists so echo-mem runs on any
#: Postgres would have run only on the newest one, decided by whichever
#: pg_dump happened to be on the regenerating machine's PATH.
DROPPED_SETTINGS = {
    "statement_timeout",
    "lock_timeout",
    "idle_in_transaction_session_timeout",
    "transaction_timeout",
}

#: Settings the baseline may carry, with the release each arrived in. The
#: newest is `default_table_access_method` at PostgreSQL 12, which is below
#: anything pgvector supports, so this set is safe on every server that could
#: run echo-mem at all.
#:
#: A total mapping, not a filter: a setting in neither set stops the
#: regeneration and names itself. A future pg_dump adding another GUC is then
#: a decision somebody makes here, rather than a failure a customer meets on
#: an older server.
KEPT_SETTINGS = {
    "client_encoding": "7.1",
    "standard_conforming_strings": "8.2",
    "check_function_bodies": "7.4",
    "xmloption": "8.3",
    "client_min_messages": "7.1",
    "row_security": "9.5",
    "default_tablespace": "8.0",
    "default_table_access_method": "12",
}

_SET = re.compile(r"^SET\s+([a-z_]+)\s*=")


class UnknownSetting(Exception):
    """A `SET` nobody has decided about. See KEPT_SETTINGS."""


def _admin(url: str, database: str) -> str:
    parts = urlparse(url)
    return urlunparse(parts._replace(path=f"/{database}"))


def clean(dump: str) -> str:
    """Everything that is not schema, and the schema AGE leaves behind.

    `\\restrict` is a psql directive newer dumps carry and older clients choke
    on; the two `Dumped by` lines name a version and would make this file
    change for no reason on a different machine; `ag_catalog` is AGE's, and a
    fresh install has never heard of it.

    The `SET` lines are the part that decides which servers this file runs on,
    so they are sorted rather than copied: see DROPPED_SETTINGS.
    """
    kept = []
    for line in dump.split("\n"):
        if line.startswith(("\\restrict", "\\unrestrict")):
            continue
        if line.startswith(("-- Dumped from", "-- Dumped by")):
            continue
        if line.strip() == "CREATE SCHEMA ag_catalog;":
            continue
        if "Name: ag_catalog; Type: SCHEMA" in line:
            continue
        setting = _SET.match(line)
        if setting:
            name = setting.group(1)
            if name in DROPPED_SETTINGS:
                continue
            if name not in KEPT_SETTINGS:
                raise UnknownSetting(
                    f"pg_dump emitted `SET {name}`, which nobody has decided "
                    f"about. If every supported server has it, add it to "
                    f"KEPT_SETTINGS with the release it arrived in; if it is "
                    f"a dump-session knob, add it to DROPPED_SETTINGS."
                )
        kept.append(line)
    body = "\n".join(kept)
    body = body.replace("--\n--\n\n\n\n", "--\n")
    return re.sub(r"\n{4,}", "\n\n\n", body).lstrip("\n")


def main() -> int:
    url = os.environ.get("ECHO_MEMORY_DATABASE_URL")
    if not url:
        print("set ECHO_MEMORY_DATABASE_URL to a server with Apache AGE", file=sys.stderr)
        return 2

    import psycopg
    from alembic import command

    from echo_memory.cli.initdb import _config

    with psycopg.connect(_admin(url, "postgres"), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{SCRATCH}"')
        conn.execute(f'CREATE DATABASE "{SCRATCH}"')

    scratch_url = _admin(url, SCRATCH)
    # Belt as well as braces. env.py prefers a url the caller set, so passing
    # one is enough - but this script exists to be run by hand against a
    # server whose maintenance database is one typo away, and the first time
    # it ran it put the whole schema into `postgres` because env.py did not
    # prefer it yet. Removing the variable for the duration means there is
    # nothing left for a future edit to prefer by accident.
    previous = os.environ.pop("ECHO_MEMORY_DATABASE_URL", None)
    try:
        command.upgrade(_config(scratch_url), "head")
    finally:
        if previous is not None:
            os.environ["ECHO_MEMORY_DATABASE_URL"] = previous

    parts = urlparse(scratch_url)
    env = dict(os.environ)
    if parts.password:
        env["PGPASSWORD"] = parts.password
    dump = subprocess.run(
        [
            "pg_dump", "--schema-only", "--no-owner", "--no-privileges",
            "--no-comments", "-h", parts.hostname or "localhost",
            "-p", str(parts.port or 5432), "-U", parts.username or "postgres",
            "-d", SCRATCH,
        ],
        check=True, capture_output=True, text=True, env=env,
    ).stdout

    BASELINE.write_text(HEADER + clean(dump))
    print(f"wrote {BASELINE} ({len(BASELINE.read_text().splitlines())} lines)")

    with psycopg.connect(_admin(url, "postgres"), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{SCRATCH}"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
