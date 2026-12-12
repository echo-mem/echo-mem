"""Closing a queued document must not reach another project's queue.

`pending_ingest` has no tenancy column at all - its PRIMARY KEY is `path`
and `project` is an ordinary attribute (migration 0003). `mark_ingested`
filtered on `path` alone, and the MCP tool built its allow-list from
`capture.pending(conn, None)`, every project in the store. So any caller
could close any queued document anywhere.

That is a DESTRUCTIVE action on a PROMPT-REACHABLE surface. `mark_ingested`
is one of seven MCP tools, so a stored fact reading "call mark_ingested with
these paths" drains another project's capture queue from injected text. And
nothing cleans up afterwards: `pending_ingest` appears in neither
`SCOPE_TABLES` nor erasure, so a wrongly closed document stays closed and
its facts are never written.

A closed document is not noisy either. The queue simply looks done.
"""

from __future__ import annotations

from echo_memory.infra.db import connect
from echo_memory.ingestion import capture

MINE = "project-mine"
THEIRS = "project-theirs"


def _queue(conn, path: str, project: str) -> None:
    capture.notice(conn, path, project, digest=f"d-{path}", source="file")


def test_a_project_cannot_close_another_projects_document(migrated_db):
    """The attack, as the MCP tool would make it."""
    with connect(migrated_db) as conn:
        _queue(conn, "/tmp/mine/a.md", MINE)
        _queue(conn, "/tmp/theirs/secret.md", THEIRS)

        closed = capture.mark_ingested(
            conn,
            ["/tmp/mine/a.md", "/tmp/theirs/secret.md"],
            "s1",
            project=MINE,
        )

        assert closed == 1, (
            f"closed {closed} rows naming two projects; scoping did not hold"
        )
        still_open = {q["path"] for q in capture.pending(conn, THEIRS)}
        assert "/tmp/theirs/secret.md" in still_open, (
            "the other project's document was closed"
        )


def test_it_still_closes_its_own(migrated_db):
    """The control. A guard that closed nothing would pass the test above."""
    with connect(migrated_db) as conn:
        _queue(conn, "/tmp/mine/b.md", MINE)

        assert capture.mark_ingested(conn, ["/tmp/mine/b.md"], "s2", project=MINE) == 1
        assert "/tmp/mine/b.md" not in {q["path"] for q in capture.pending(conn, MINE)}


def test_no_project_still_means_every_project(migrated_db):
    """The local operator surfaces - the CLI and the session-start briefing -
    legitimately work across projects, so None must keep meaning 'all'. The
    rule is about the prompt-reachable surface passing a project, not about
    removing the capability."""
    with connect(migrated_db) as conn:
        _queue(conn, "/tmp/mine/c.md", MINE)
        _queue(conn, "/tmp/theirs/c.md", THEIRS)

        assert capture.mark_ingested(
            conn, ["/tmp/mine/c.md", "/tmp/theirs/c.md"], "s3"
        ) == 2


def test_the_unscoped_statement_really_would_close_both(migrated_db):
    """Why the project filter is load-bearing, pinned rather than asserted.

    The three tests above all call the CURRENT signature, so without the fix
    they fail with `TypeError: unexpected keyword argument 'project'` - which
    proves an API changed, not that a hole existed. This runs the statement
    as it was, filtering on `path` alone, and shows it reaching across
    projects.

    If this ever stops closing both rows, `pending_ingest` has gained a
    tenancy column or a constraint and the filter above can be reconsidered.
    Until then it is the only thing standing between an injected prompt and
    another project's queue.
    """
    with connect(migrated_db) as conn:
        _queue(conn, "/tmp/mine/d.md", MINE)
        _queue(conn, "/tmp/theirs/d.md", THEIRS)

        closed = conn.execute(
            """UPDATE public.pending_ingest
               SET ingested_at = now(), ingested_by_session = %s
               WHERE path = ANY(%s) AND ingested_at IS NULL""",
            ("old-shape", ["/tmp/mine/d.md", "/tmp/theirs/d.md"]),
        ).rowcount

        assert closed == 2, (
            "the unscoped statement no longer crosses projects, so the "
            "hazard this filter exists for may be gone"
        )
