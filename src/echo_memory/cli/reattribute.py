"""echo-memory reattribute: set the project on facts written before the
project dimension existed.

Migration 0003 backfills every pre-existing fact to 'unknown' rather than
guessing, because session ids are per-install and a migration in an
open-source repo has no business hardcoding one person's history. This is the
operator-side other half: they know which session was which project, so they
say so once and the graph stops saying 'unknown'.

Deliberately keyed on session_id rather than a date range or a node name: a
session is the one thing that was unambiguously inside a single project, and
it's what provenance already records."""


from echo_memory.graph import epoch as graph_epoch
from echo_memory.infra.project import UNKNOWN as UNATTRIBUTED
from echo_memory.infra.project import normalize


class ReattributionError(Exception):
    pass


def sessions_by_project(conn, group_id: str) -> list[dict]:
    """Every session that has written to this scope, with its current project
    attribution and fact count, so the operator can see what needs saying."""
    # A listing and nothing else. The two statements below it are
    # read-modify-writes, which is why they moved last rather than first;
    # `exchange/importer._set_origin` is the same shape at its smallest.
    rows = conn.execute(
        """SELECT provenance ->> 'session_id', project, count(*)
             FROM public.graph_edge
            WHERE group_id = %s
            GROUP BY 1, 2""",
        (group_id,),
    ).fetchall()
    return sorted(
        ({"session_id": s, "project": p, "facts": n} for s, p, n in rows),
        key=lambda r: (r["project"] or "", r["session_id"] or ""),
    )


def reattribute(conn, group_id: str, session_id: str, project: str) -> int:
    """Point every fact from one session at a project. Returns the number of
    facts changed."""
    # One transaction. `infra/db.connect` is autocommit, so without this the
    # write below commits and the epoch bump is a separate transaction that
    # may not happen. A reader would then hold a CSR that claims to match a
    # store this has already changed - a wrong answer, not a slow one. The
    # bump used to be inside `mirror.reconcile`, in the same statement
    # sequence as the write, which is what made it safe before.
    with conn.transaction():
        project = normalize(project)
        rows = conn.execute(
            """UPDATE public.graph_edge
                  SET project = %s
                WHERE group_id = %s
                  AND provenance ->> 'session_id' = %s
            RETURNING edge_id""",
            (project, group_id, session_id),
        ).fetchall()
        if rows:
            graph_epoch.bump_epoch(conn, group_id)
        return len(rows)


def render_sessions(scope: str, sessions: list[dict]) -> str:
    if not sessions:
        return f"No facts recorded in {scope} yet.\n"

    lines = [f"Sessions that have written to {scope}:", ""]
    for s in sessions:
        project = s["project"] or "unknown"
        marker = "  " if project != "unknown" else "! "
        lines.append(f"{marker}{project:<20} {s['facts']:>4} facts   session {s['session_id']}")
    if any((s["project"] or "unknown") == "unknown" for s in sessions):
        lines += [
            "",
            "Facts marked unknown predate the project dimension. Attribute them with:",
            f"  echo-memory --scope {scope} reattribute --session <id> --project <name>",
        ]
    return "\n".join(lines) + "\n"


# --- agent attribution, recovered rather than asserted -------------------------
#
# Project attribution above is operator knowledge: only a human knows which
# project a session belonged to, so a human says so. Agent attribution is not
# like that. Guessing it is precisely what migration 0011 refused to do when it
# backfilled absent agent_ids to 'unknown' instead of to 'claude-code', and that
# refusal was right: a fact claiming an author it cannot support is worse than
# one admitting it has none.
#
# There is one case where it does not have to be a guess. A session is one
# tool's conversation, so if some facts from a session carry a real agent_id and
# others carry none, the others were written by that same tool - evidence from
# inside the store, not recollection from outside it. Where a session offers no
# such evidence, or offers two different agents, this refuses rather than
# picking one.


def agent_evidence(conn, group_id: str) -> list[dict]:
    """Per session: how many facts lack an author, and what the rest of that
    session says about who wrote them."""
    rows = conn.execute(
        """SELECT provenance ->> 'session_id', agent_id, count(*)
             FROM public.graph_edge
            WHERE group_id = %s
            GROUP BY 1, 2""",
        (group_id,),
    ).fetchall()

    by_session: dict[str, dict[str, int]] = {}
    for session, agent, n in rows:
        # An absent agent_id and the literal 'unknown' are the same condition
        # wearing two hats: AGE dropped a property whose value was null at
        # CREATE, so a writer that passed None left no key, and migration 0011
        # turned what it could find into 'unknown'. On `graph_edge` the first
        # of those is a real SQL NULL, which is the same test.
        by_session.setdefault(session, {})[agent or UNATTRIBUTED] = n

    evidence = []
    for session, tally in by_session.items():
        missing = tally.get(UNATTRIBUTED, 0)
        if not missing:
            continue
        attributed = {a: n for a, n in tally.items() if a != UNATTRIBUTED}
        evidence.append({
            "session_id": session,
            "missing": missing,
            "attributed": attributed,
            # One agent and only one. Two would mean the session id is shared
            # by two tools, and then nothing here can say which wrote what.
            "recoverable_as": next(iter(attributed)) if len(attributed) == 1 else None,
        })
    # `or ""` for the reason `sessions_by_project` has it. Through Cypher an
    # absent provenance.session_id arrived as the STRING "None" - str(None) -
    # so every key was a str and this sorted. `provenance ->> 'session_id'`
    # returns SQL NULL instead, so two entries that tie on recoverable_as and
    # differ None-vs-str raise TypeError inside the sort. The guard went into
    # the sibling function in the same rewrite and was missed here.
    return sorted(
        evidence,
        key=lambda e: (e["recoverable_as"] is None, e["session_id"] or ""),
    )


def reattribute_agent(conn, group_id: str, session_id: str) -> int:
    """Give one session's unattributed facts the author the rest of that
    session already evidences. Refuses when the session does not evidence one,
    because the alternative is inventing provenance."""
    # One transaction. `infra/db.connect` is autocommit, so without this the
    # write below commits and the epoch bump is a separate transaction that
    # may not happen. A reader would then hold a CSR that claims to match a
    # store this has already changed - a wrong answer, not a slow one. The
    # bump used to be inside `mirror.reconcile`, in the same statement
    # sequence as the write, which is what made it safe before.
    with conn.transaction():
        match = next(
            (e for e in agent_evidence(conn, group_id) if e["session_id"] == session_id), None
        )
        if match is None:
            raise ReattributionError(f"session {session_id} has no unattributed facts")
        if match["recoverable_as"] is None:
            found = ", ".join(sorted(match["attributed"])) or "nothing"
            raise ReattributionError(
                f"session {session_id} does not evidence one author ({found}), so its "
                f"{match['missing']} unattributed fact(s) stay unattributed. They predate "
                "attribution and there is nothing in the store that can recover them."
            )

        agent = match["recoverable_as"]
        # The two-armed predicate is the same condition wearing two hats, and it
        # survives the move with a different reason on the second arm. AGE
        # dropped a null-valued property at CREATE, so a fact written without an
        # author carried no key; migration 0003 backfilled the literal 'unknown'
        # into what it could find. On `graph_edge` the missing key is a real SQL
        # NULL, so the arm that used to mean "no property" now means "no value".
        rows = conn.execute(
            """UPDATE public.graph_edge
                  SET agent_id = %s
                WHERE group_id = %s
                  AND provenance ->> 'session_id' = %s
                  AND (agent_id = %s OR agent_id IS NULL)
            RETURNING edge_id""",
            (agent, group_id, session_id, UNATTRIBUTED),
        ).fetchall()
        if rows:
            graph_epoch.bump_epoch(conn, group_id)
        return len(rows)


def render_agent_evidence(scope: str, evidence: list[dict]) -> str:
    if not evidence:
        return f"Every fact in {scope} records who wrote it.\n"

    lines = [f"Facts in {scope} with no recorded author:", ""]
    for e in evidence:
        if e["recoverable_as"]:
            lines.append(
                f"  {e['missing']:>3} fact(s)  session {e['session_id']}  "
                f"-> {e['recoverable_as']} (the rest of the session says so)"
            )
        else:
            found = ", ".join(f"{a} x{n}" for a, n in sorted(e["attributed"].items()))
            lines.append(
                f"! {e['missing']:>3} fact(s)  session {e['session_id']}  "
                f"-> unrecoverable ({found or 'no attributed fact in this session'})"
            )

    if any(e["recoverable_as"] for e in evidence):
        lines += [
            "",
            "Recover the evidenced ones with:",
            f"  echo-memory --scope {scope} reattribute --agent --session <id>",
        ]
    if any(not e["recoverable_as"] for e in evidence):
        lines += [
            "",
            "The rest stay unattributed. Nothing in the store says who wrote them, and",
            "a fact claiming an author it cannot support is worse than one admitting",
            "it has none.",
        ]
    return "\n".join(lines) + "\n"
