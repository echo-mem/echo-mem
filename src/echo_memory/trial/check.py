"""The automated half of criterion 6: find the things a human should look at.

Criterion 6's two error bars ("at most 1 duplicate node created by entity
resolution", "zero cases of two distinct entities incorrectly merged into one
node") are both about entity resolution getting it wrong in opposite
directions: splitting one entity across two nodes, or collapsing two into
one. Neither is detectable by the resolver itself, because if it could detect
them it wouldn't have made the mistake. So this doesn't judge; it surfaces
candidates and lets `echo-memory trial dup/not-dup/bad-merge/merge-ok` record
the verdict.

Split candidates come from the resolver's own LOW_THRESHOLD: any two nodes
that ended up separate despite being similar enough that the resolver would
have flagged them as ambiguous had they met in one call. That's exactly the
gap left by the known in-batch limitation documented in ingestion/resolution.py.

Collapse candidates are the `entity_resolved` audit entries: every place a
mention was folded into an existing node. Exact name matches are excluded by
default (they're the common case and nearly always right, and drowning the
review list makes it get skipped); `--all` includes them."""

from datetime import UTC, date, datetime

from echo_memory.infra.project import UNKNOWN as UNKNOWN_PROJECT
from echo_memory.ingestion.resolution import LOW_THRESHOLD, _differing_numeric_tokens
from echo_memory.trial import observations

# Bounded per node rather than a full pairwise scan: this produces a list a
# human reads, and the nearest few neighbours are where a split would hide.
NEIGHBOURS_PER_NODE = 5

EXACT_MATCH_DETAIL = "exact match"


def _unquote(value) -> str:
    return str(value).strip('"')


def _names_for(conn, group_id: str, node_ids: list[str]) -> dict[str, str]:
    if not node_ids:
        return {}
    rows = conn.execute(
        """SELECT node_id::text, name, type
             FROM public.graph_node
            WHERE group_id = %s
              AND node_id = ANY(%s::text[]::bigint[])""",
        (group_id, [str(nid) for nid in node_ids]),
    ).fetchall()
    # Name and type kept apart. The display form carries the type because a
    # reader needs it to judge a pair, and _exact_match does not look at type
    # at all - so a certainty test has to compare what the resolver compares,
    # which is the bare name.
    # No `_unquote`: these are text columns, so psycopg hands back the real
    # string. Stripping would eat a quote somebody put in an entity name.
    return {str(node_id): (name, type_) for node_id, name, type_ in rows}


def _display(name_and_type: tuple[str, str] | None) -> str:
    if name_and_type is None:
        return "?"
    name, type_ = name_and_type
    return f"{name} ({type_})"


def _projects_by_node(conn, group_id: str) -> dict[str, set[str]]:
    """Which projects talk about each node.

    A node has no project of its own - `project` lives on the edge, because a
    fact is authored in one project while a node like Postgres can be
    referenced from several (see migration 0003). So a node's projects are
    derived from the facts it takes part in."""
    rows = conn.execute(
        """SELECT start_id::text, end_id::text, project
             FROM public.graph_edge
            WHERE group_id = %s
              AND t_invalid IS NULL""",
        (group_id,),
    ).fetchall()
    by_node: dict[str, set[str]] = {}
    for source_id, target_id, project in rows:
        name = project or UNKNOWN_PROJECT
        by_node.setdefault(str(source_id), set()).add(name)
        by_node.setdefault(str(target_id), set()).add(name)
    return by_node


def _judged_pairs(conn, group_id: str) -> set[tuple[str, str]]:
    rows = conn.execute(
        """SELECT node_ids FROM public.trial_observation
           WHERE group_id = %s AND node_ids IS NOT NULL""",
        (group_id,),
    ).fetchall()
    return {tuple(node_ids) for (node_ids,) in rows}


def duplicate_candidates(
    conn, group_id: str, threshold: float = LOW_THRESHOLD, all_projects: bool = False
) -> list[dict]:
    """Node pairs similar enough to be one entity split in two, minus any pair
    already judged either way.

    Same-project pairs come first, because those are the ones that plausibly
    are one entity: `dugout-be` and `Eigon` scoring 0.6 is two unrelated
    codebases sharing vocabulary, not a split entity. Cross-project pairs are
    suppressed by default rather than dropped - `all_projects=True` returns
    them, and the count is always reported so a suppressed backlog can never
    read as an empty one.

    This is only possible because migration 0003 put `project` on every fact.
    Before that the whole list was undifferentiated."""
    rows = conn.execute(
        """
        SELECT a.node_id::text, near.node_id::text, near.similarity
        FROM public.node_embedding a
        CROSS JOIN LATERAL (
            SELECT b.node_id, -(b.embedding <#> a.embedding) AS similarity
            FROM public.node_embedding b
            WHERE b.group_id = a.group_id AND b.node_id <> a.node_id
            ORDER BY b.embedding <#> a.embedding
            LIMIT %s
        ) AS near
        WHERE a.group_id = %s AND near.similarity >= %s
        """,
        (NEIGHBOURS_PER_NODE, group_id, threshold),
    ).fetchall()

    # The LATERAL is directional: a's neighbour list and b's both contain the
    # pair. Collapse to one entry per unordered pair, keeping the max score
    # (they're symmetric, so this is really just picking one).
    best: dict[tuple[str, str], float] = {}
    for a_id, b_id, similarity in rows:
        pair = tuple(sorted((a_id, b_id)))
        best[pair] = max(best.get(pair, 0.0), float(similarity))

    judged = _judged_pairs(conn, group_id)
    open_pairs = {pair: score for pair, score in best.items() if pair not in judged}
    if not open_pairs:
        return []

    projects = _projects_by_node(conn, group_id)
    names = _names_for(conn, group_id, sorted({nid for pair in open_pairs for nid in pair}))
    candidates = []
    for pair, score in open_pairs.items():
        shared = projects.get(pair[0], set()) & projects.get(pair[1], set())
        a, b = names.get(pair[0]), names.get(pair[1])
        candidates.append(
            {
                "node_ids": list(pair),
                "names": [_display(a), _display(b)],
                "similarity": score,
                # The one duplicate signal this store's own calibration
                # supports. Two nodes with the same name in one scope are the
                # same entity by the resolver's own definition - _exact_match
                # would have returned one for a mention of the other - so this
                # is not a similarity judgement at all. Everything else sits in
                # [0.477, 0.927] where confirmed-same and confirmed-distinct
                # pairs overlap and the AUC interval includes chance; mixing
                # the two into one ranked list buries the certainty in a
                # hundred coin flips, which is how a live duplicate written
                # this morning sat unnoticed at the top of the queue.
                "certain": bool(a and b and a[0].lower() == b[0].lower()),
                # Two names that disagree about a number are usually two
                # things: PR #3551 against PR #3552, Issue #3153 against Issue
                # #3156. graphify mints an entity per PR and per issue, and
                # those pairs score 0.98 against each other, so they took 232
                # of the 451 rows here - 51% of a queue whose whole job is to
                # be read by a person.
                #
                # Sorted down, never hidden. The same predicate is used at the
                # silent-merge boundary, where a false positive costs one
                # round trip; as a hide rule the cost inverts, and it is wrong
                # often enough to matter. Four of the sixteen confirmed-same
                # pairs this store has - a quarter of its entire positive
                # class - disagree about a number: 'USD_INR_RATE' against
                # 'USD INR rate September 2026' is one entity, and so is 'Fork
                # issue sweep #2593-3299' against 'Fork issue sweep 3'. Hiding
                # those removes a real duplicate from the only surface that
                # can catch it. Ranking them costs a scroll.
                "differs_numerically": bool(
                    a and b and _differing_numeric_tokens(a[0], b[0])
                ),
                "same_project": bool(shared),
                "projects": sorted(
                    projects.get(pair[0], set()) | projects.get(pair[1], set())
                ),
            }
        )
    if not all_projects:
        candidates = [c for c in candidates if c["same_project"]]
    # Certain first, then same-project, then pairs that do not disagree about a
    # number, then most similar within each group.
    return sorted(
        candidates,
        key=lambda c: (
            not c["certain"],
            not c["same_project"],
            c["differs_numerically"],
            -c["similarity"],
        ),
    )


def unreviewed_resolutions(conn, group_id: str, include_exact: bool = False) -> list[dict]:
    """`entity_resolved` audit entries with no recorded verdict yet."""
    sql = """
        SELECT ae.id, ae."timestamp", ae.affected_node_id::text, ae.resolution_detail,
               ae.summary, ae.session_id
        FROM public.audit_entry ae
        LEFT JOIN public.trial_observation obs ON obs.audit_entry_id = ae.id
        WHERE ae.group_id = %s AND ae.mutation_type = 'entity_resolved'
          AND obs.id IS NULL
    """
    params: list = [group_id]
    if not include_exact:
        sql += " AND ae.resolution_detail IS DISTINCT FROM %s"
        params.append(EXACT_MATCH_DETAIL)
    sql += ' ORDER BY ae."timestamp", ae.id'

    rows = conn.execute(sql, tuple(params)).fetchall()
    names = _names_for(conn, group_id, [r[2] for r in rows if r[2] is not None])
    return [
        {
            "audit_entry_id": r[0],
            "timestamp": r[1],
            "node_id": r[2],
            "node_name": _display(names.get(r[2])),
            "resolution_detail": r[3],
            "summary": r[4],
            "session_id": r[5],
        }
        for r in rows
    ]


def _elapsed(trial: dict, today: date) -> dict:
    """Day 1 is the start date itself, so a trial started today reads as
    "day 1 of 21" rather than day 0."""
    day = (today - trial["started_on"]).days + 1
    return {
        "started_on": trial["started_on"],
        "cap_days": trial["cap_days"],
        "day": day,
        "days_left": max(trial["cap_days"] - day, 0),
        "expired": day > trial["cap_days"],
    }


def suppressed_pair_count(conn, group_id: str) -> int:
    """How many open pairs are hidden because they span unrelated projects.
    Always reported, so a suppressed backlog never renders as an empty one."""
    everything = duplicate_candidates(conn, group_id, all_projects=True)
    return sum(1 for c in everything if not c["same_project"])


def recoverable_attributions(conn, group_ids: list[str]) -> int:
    """How many unattributed facts an operator could actually recover.

    `reattribute --agent` never guesses. It recovers a session's authorless
    facts only when another fact from the SAME session carries a real agent
    id, because a session belongs to one tool's conversation - and it refuses
    when a session offers no such evidence, or offers two different agents.

    Counted separately because the two numbers ask for different things. Facts
    that can be recovered are a chore. Facts that cannot are a permanent hole
    in the evidence, and telling an operator to go and recover them sends them
    to a command that will correctly do nothing. In the author's own store all
    26 are of the second kind, and the advice had been offered for all 26.
    """
    from echo_memory.cli.reattribute import agent_evidence

    return sum(
        row["missing"]
        for group_id in group_ids
        for row in agent_evidence(conn, group_id)
        if row.get("recoverable_as")
    )


def unattributed_facts(conn, group_ids: list[str]) -> int:
    """Facts that cannot say who wrote them.

    Two shapes, and counting only the first hid the second for ten days:

      - `agent_id` is the literal 'unknown', the 0003 backfill placeholder.
        Found live on 2026-08-29: migration 0007 had shipped but was never
        applied to the trial database, leaving 58 such facts.
      - `agent_id` is missing outright. Apache AGE drops a property whose value
        is null at CREATE, so a writer that passed None left no key at all
        rather than a null one. A long-lived MCP server process that imported
        the package before `agent_id` shipped on 2026-08-23 kept doing exactly
        that until 2026-09-03 - 30 facts in the author's own store.

    `IS NULL` in AGE matches an absent key as well as a null value, which is
    what makes one clause cover both. Missing the second shape meant `health`
    reported "every fact has a recorded author" over a store where thirty had
    none, and the criterion 6 gate's `unattributed == 0` passed the same way -
    a measurement blind spot in the thing built to do the measuring."""
    # Both shapes in one clause, which is the point the docstring above
    # makes: migration 0003 backfilled a literal 'unknown', and AGE drops a
    # null property at CREATE so an older fact carries no key at all. On
    # `graph_edge` the second shape is a real SQL NULL, so `IS NULL` covers
    # it for a different reason than it used to - the clause is unchanged and
    # the reason is not.
    row = conn.execute(
        """SELECT count(*)
             FROM public.graph_edge
            WHERE (agent_id = %s OR agent_id IS NULL)
              AND group_id = ANY(%s)""",
        (UNKNOWN_PROJECT, list(group_ids)),
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def build_report(
    conn, config, today: date | None = None, include_exact: bool = False,
    all_projects: bool = False,
) -> dict:
    """Criterion 6 as it stands right now, across both scopes: the trial clock,
    the recorded tallies, and what's still waiting on a human."""
    today = today or datetime.now(UTC).date()
    group_ids = [config.group_id(scope) for scope in ("solo", "shared")]

    trial = observations.get_trial(conn)
    open_items = {
        scope: {
            "duplicate_candidates": duplicate_candidates(
                conn, config.group_id(scope), all_projects=all_projects
            ),
            "unreviewed_resolutions": unreviewed_resolutions(
                conn, config.group_id(scope), include_exact=include_exact
            ),
            "suppressed_pairs": 0 if all_projects
            else suppressed_pair_count(conn, config.group_id(scope)),
        }
        for scope in ("solo", "shared")
    }

    tallies = observations.counts(
        conn, group_ids, since=trial["started_on"] if trial else None
    )
    unattributed = unattributed_facts(conn, group_ids)
    return {
        "unattributed_facts": unattributed,
        "recoverable_attributions": recoverable_attributions(conn, group_ids),
        "trial": _elapsed(trial, today) if trial else None,
        "counts": tallies,
        "open": open_items,
        "n_open_pairs": sum(len(s["duplicate_candidates"]) for s in open_items.values()),
        "n_unreviewed": sum(len(s["unreviewed_resolutions"]) for s in open_items.values()),
        "n_suppressed_pairs": sum(s["suppressed_pairs"] for s in open_items.values()),
        "met": {
            # The guard this used to carry was right about the danger and wrong
            # about the scope. A fact whose author was never recorded cannot
            # evidence a CROSS-tool save, because 'unknown' compares unequal to
            # every real agent id and would satisfy `written_by != recalled_by`
            # for the wrong reason - so observations.counts now excludes such a
            # save, by its own evidence, one save at a time.
            #
            # Requiring the whole store to be attributed instead refused two
            # saves that name real tools at both ends over twenty-seven
            # unrelated facts from sessions that hold nothing attributable. The
            # check's own message called those unrecoverable, which made this a
            # bar nothing could ever clear - and an unclearable bar is not a
            # gate, it is a wall. The count is still reported, because a store
            # losing authorship is worth seeing; it just no longer invalidates
            # evidence that stands on its own.
            "saves": tallies["cross_tool_saves"] >= observations.REQUIRED_SAVES,
            "duplicates": tallies["duplicates"] <= observations.MAX_DUPLICATES,
            "bad_merges": tallies["bad_merges"] <= observations.MAX_BAD_MERGES,
        },
    }
