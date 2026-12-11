"""echo-memory init-db: create or upgrade the schema from the installed package.

There are two entry points into the schema and this command picks between
them. An EMPTY database gets `migrations/baseline.sql`, the whole schema in
one file, and is then stamped at the chain's head. A database that already
has our tables, at whatever revision, is upgraded through the chain as
before.

The split exists because migration 0001 opens with `CREATE EXTENSION age`.
Every store built before this change came through that line, so the chain has
to keep working; but a new store does not need the extension at all, and
requiring it is what kept echo-mem off RDS, Aurora, Cloud SQL, Neon and
Supabase. A fresh install now needs pgvector and nothing else.

The two paths must produce the same schema, and that is not a thing to
believe: `tests/integration/test_the_two_install_paths_agree.py` builds a
database each way and compares them object by object.

`pip install echo-mem` ships the code, the CLI and all six migration scripts,
but not `alembic.ini` - that file lives at the repository root and is not
package data. So a pip-installed user had the migrations on disk and no
supported way to run them: `alembic upgrade head` finds no config, and pointing
`-c` at a file they do not have is not an instruction anyone can follow. The
published package could not create its own database.

This drives Alembic through its Python API against the migrations inside the
installed package, so the pip path works without a git clone. Running it from a
clone is equivalent to `alembic upgrade head`; there is deliberately no second
code path for the two cases.

It does NOT create the database or install the extensions. Apache AGE and
pgvector are server-side extensions that a client cannot conjure, so a missing
one is reported as the setup step it is rather than as a stack trace."""

from importlib import resources

from alembic import command
from alembic.config import Config as AlembicConfig

# Reported as setup instructions rather than tracebacks: each is a thing the
# user must do to their server, not a bug in this command.
_EXTENSION_HINTS = {
    "age": (
        "Apache AGE is not installed on this server, and this database is part "
        "way through the migration chain, which needs it: migration 0001 creates "
        "the extension and migrations up to 0046 read through it.\n"
        "A FRESH database does not need AGE at all - delete this one, or point "
        "ECHO_MEMORY_DATABASE_URL at an empty database, and init-db installs the "
        "schema in one step without it.\n"
        "To upgrade this one in place you need a server with AGE. The "
        "docker-compose.yml in the repo builds a Postgres image with AGE and "
        "pgvector already present:\n"
        "  docker compose up -d"
    ),
    "vector": (
        "pgvector is not installed on this server. Echo Memory stores embeddings "
        "in it. See docker-compose.yml, or install the extension on your Postgres."
    ),
}


def psycopg3_url(database_url: str) -> str:
    """Name the driver SQLAlchemy should use, rather than letting it guess.

    A bare `postgresql://` makes SQLAlchemy reach for psycopg2, which nothing
    here depends on - this package pins psycopg[binary]>=3 - so the failure is
    `ModuleNotFoundError: No module named 'psycopg2'` from inside Alembic,
    which reads as a broken install rather than a URL missing four characters.

    This used to live only in migrations/env.py, applied when
    ECHO_MEMORY_DATABASE_URL was set. That made the coupling invisible from the
    CLI, which always sets it, and fatal for every other caller: echo-mem-cloud
    carries a comment about discovering it, and `quickstart` - the command whose
    entire job is a first run - could not complete a single migration.
    """
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return database_url


def _config(database_url: str) -> AlembicConfig:
    """Point Alembic at the migrations inside the installed package rather than
    at a repo-relative path, which is what makes this work after a pip install."""
    migrations = resources.files("echo_memory") / "migrations"
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(migrations))
    cfg.set_main_option("sqlalchemy.url", psycopg3_url(database_url))
    return cfg


def explain(error: Exception) -> str | None:
    """A setup instruction for a missing extension, or None if this error is
    something else and should surface as itself."""
    text = str(error).lower()
    for name, hint in _EXTENSION_HINTS.items():
        if f'extension "{name}"' in text or f"extension {name}" in text:
            return hint
    return None


def head_revision() -> str:
    """The chain's head, read from the scripts rather than written down here.

    A constant would be one more thing to remember on the day somebody adds
    migration 0048, and forgetting it stamps every fresh install one revision
    short - which then runs 0048 against a schema that already has it.
    """
    from alembic.script import ScriptDirectory

    head = ScriptDirectory.from_config(_config("postgresql://unused/unused")).get_current_head()
    if head is None:  # pragma: no cover - the package always ships migrations
        raise RuntimeError("no migration scripts found in the installed package")
    return head


#: Tables this schema owns. Used only to tell an empty database from one of
#: ours; `alembic_version` alone is not enough, because a database stamped by
#: hand and never migrated would look installed and a database created by an
#: older client would look empty.
_OURS = ("graph_edge", "graph_node", "audit_entry", "fact_embedding")


def is_empty(conn) -> bool:
    """Whether this database has no Echo Memory schema at all.

    Deliberately not "has no tables": the database may be shared with an
    application's own tables, and refusing to install beside them would be a
    restriction nobody asked for. It asks whether anything of OURS is there,
    `alembic_version` included, because a half-created schema must take the
    chain rather than have the baseline run over the top of it.
    """
    (found,) = conn.execute(
        """SELECT count(*)
             FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_name = ANY(%s)""",
        (["alembic_version", *_OURS],),
    ).fetchone()
    return int(found) == 0


def baseline_sql() -> str:
    """The whole schema as one script, read from the installed package."""
    return (resources.files("echo_memory") / "migrations" / "baseline.sql").read_text()


def install_baseline(database_url: str) -> None:
    """Create the schema in one step, then stamp it at the chain's head.

    One transaction. A baseline that half-applies leaves a database that is
    neither empty nor installed, and the next run of this command would see
    our tables, take the chain, and fail at 0001 on a table that already
    exists - a confusing end to a problem that a rollback makes invisible.

    The stamp is inside the same transaction for the same reason: a schema
    with no `alembic_version` row is a database that every later `init-db`
    tries to build from scratch.
    """
    import psycopg

    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(baseline_sql())
            cur.execute(
                "INSERT INTO public.alembic_version (version_num) VALUES (%s)",
                (head_revision(),),
            )
        conn.commit()


def upgrade(database_url: str, revision: str = "head") -> None:
    """Install or upgrade, whichever this database needs.

    An explicit `revision` is somebody asking for a particular point in the
    chain, so it always takes the chain. The baseline is only for the default
    "bring this database up to date" case on a database that has nothing.
    """
    if revision == "head":
        import psycopg

        with psycopg.connect(database_url) as conn:
            fresh = is_empty(conn)
        if fresh:
            install_baseline(database_url)
            return
    command.upgrade(_config(database_url), revision)


def current(database_url: str) -> None:
    command.current(_config(database_url), verbose=True)
