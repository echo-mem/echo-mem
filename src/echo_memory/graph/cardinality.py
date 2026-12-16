"""Which relations hold one value at a time, per scope, as declared.

A fact's identity is (group_id, source, target, relation_type). That is the
right key for `knows` and the wrong one for `employed_by`: a new employer is a
new target, so it is a new fact, and the old employer stays live beside it.
The store cannot tell the two relations apart by looking, because a relation
name is free text chosen by a calling model, and a store that guesses which
relations are single-valued loses more current values than one that never
retires anything (arXiv 2610.10265, Table 10: model-assigned keys at
precision 0.926-0.990 lose 0.275-0.342 of current values, where rule-assigned
keys lose 0.047).

So it is declared. Once per relation per scope, by whoever owns the scope, and
never per write: two writers disagreeing about one relation must not both be
right.

## The contract

- Undeclared means multi-valued, which is what every relation was before
  `relation_cardinality` existed. `write_episode` reads this table and, for a
  relation with no row, does exactly what it always did.
- Declaring the value a relation already has is a no-op and says so.
- Declaring the other value is refused, and the refusal names who declared
  the existing one and when. There is deliberately no "change it" in
  `declare`: going from multi to single retires facts on the next write and
  going from single to multi stops retiring them, and neither should be a
  side effect of a call that looked like a repeat.
- A declaration can be taken back with `revoke`, which returns the relation
  to undeclared. That is an operator's act - `echo-memory relation revoke` -
  and no MCP tool reaches it. It changes what LATER writes do and nothing
  else: a fact a declaration already retired stays retired, because the
  store cannot tell a value retired by a wrong declaration from one retired
  by a right one.
- Both acts are written to the audit trail, `relation_declared` and
  `relation_revoked`. The table row says who declared a relation only while
  the row exists, and a revoked declaration may already have retired facts.
- Declaring `single` is refused while any subject in the scope already holds
  more than one live value of the relation, and the refusal lists them. The
  alternative is choosing a survivor for each, which is a decision about the
  caller's data that the caller did not make.

## What `single` means, exactly

One live fact per (scope, SOURCE entity, relation). The subject is the fact's
source and the value is its target: `Alice -employed_by-> Globex`.

It is not a statement about the target. `Acme` may be the employer of any
number of sources.

**Symmetric relations are not eligible.** A relation written in either
direction - `married_to`, `paired_with` - has no fixed subject end, so
"Alice married_to Bob" and "Carol married_to Alice" are two different sources
and neither retires the other. The store has no notion of a symmetric
relation and this does not add one. Declare `single` only for a relation
that is always written subject first.
"""

from __future__ import annotations

from echo_memory.graph import relation_alias

SINGLE = "single"
MULTI = "multi"
CARDINALITIES = (SINGLE, MULTI)

#: How many conflicting subjects a refusal lists. The count is always exact;
#: this bounds the listing, because a relation declared late over a large
#: scope can conflict on thousands of subjects and a refusal is read by an
#: agent with a context window.
MAX_CONFLICTS_LISTED = 20


class CardinalityError(Exception):
    """The declaration cannot be made, and why."""


class ConflictingDeclaration(CardinalityError):
    """The relation is already declared, with the other value."""

    def __init__(self, relation_type: str, wanted: str, existing: dict):
        self.existing = existing
        super().__init__(
            f"{relation_type!r} is already declared {existing['cardinality']!r} "
            f"in this scope, by {existing['declared_by']!r} at "
            f"{existing['declared_at']}. It cannot be redeclared {wanted!r}: "
            f"that would change which facts a write retires."
        )


class LiveConflicts(CardinalityError):
    """Subjects already hold more than one live value of the relation."""

    def __init__(self, relation_type: str, conflicts: list[dict], n_subjects: int):
        self.conflicts = conflicts
        self.n_subjects = n_subjects
        shown = "; ".join(
            f"{c['subject']} ({', '.join(v['value'] for v in c['values'])})"
            for c in conflicts
        )
        more = n_subjects - len(conflicts)
        super().__init__(
            f"cannot declare {relation_type!r} single-valued: {n_subjects} "
            f"subject(s) in this scope hold more than one live value of it: "
            f"{shown}" + (f"; and {more} more" if more > 0 else "")
            + ". Nothing was declared, and no fact was changed."
        )


def existing(conn, group_id: str, relation_type: str) -> dict | None:
    row = conn.execute(
        """SELECT cardinality, declared_by, declared_at
             FROM public.relation_cardinality
            WHERE group_id = %s AND relation_type = %s""",
        (group_id, relation_type),
    ).fetchone()
    if row is None:
        return None
    return {
        "relation_type": relation_type,
        "cardinality": row[0],
        "declared_by": row[1],
        "declared_at": row[2].isoformat(),
    }


def live_conflicts(
    conn, group_id: str, relation_type: str | list[str]
) -> tuple[list[dict], int]:
    """Subjects holding more than one live value, and how many there are.

    `relation_type` is one name or every name in a slot
    (`relation_alias.slot_names`): a subject holding one live value under a
    canonical name and another under its alias holds two values of the slot.

    Each is `{subject, node_id, values: [{fact_id, value, fact, valid_from}]}`
    with the values oldest first. At most MAX_CONFLICTS_LISTED subjects are
    returned; the count is of all of them.

    `graph_edge_active_uniq` allows one live edge per (source, target,
    relation), so within one name two live rows for one source are two
    different targets. Across names of one slot they need not be: the same
    target can be live under both, and that is listed as a conflict too,
    because a single-valued write retires every live row of the slot but the
    one on its own exact (target, name).
    """
    names = [relation_type] if isinstance(relation_type, str) else list(relation_type)
    rows = conn.execute(
        """SELECT e.start_id::text, s.name, e.edge_id::text, t.name, e.fact,
                  e.t_valid
             FROM public.graph_edge e
             JOIN public.graph_node s ON s.node_id = e.start_id
             JOIN public.graph_node t ON t.node_id = e.end_id
            WHERE e.group_id = %s
              AND e.relation_type = ANY(%s::text[])
              AND e.t_invalid IS NULL
              AND e.start_id IN (
                      SELECT start_id FROM public.graph_edge
                       WHERE group_id = %s
                         AND relation_type = ANY(%s::text[])
                         AND t_invalid IS NULL
                       GROUP BY start_id
                      HAVING count(*) > 1)
            ORDER BY e.start_id, e.t_valid, e.edge_id""",
        (group_id, names, group_id, names),
    ).fetchall()
    by_subject: dict[str, dict] = {}
    for node_id, subject, edge_id, value, fact, t_valid in rows:
        entry = by_subject.setdefault(
            node_id, {"subject": subject, "node_id": node_id, "values": []}
        )
        entry["values"].append({
            "fact_id": edge_id, "value": value, "fact": fact,
            "valid_from": int(t_valid),
        })
    conflicts = list(by_subject.values())
    return conflicts[:MAX_CONFLICTS_LISTED], len(conflicts)


#: `audit_entry.session_id` for a declaration made with no session to name.
#: The MCP tool takes no session id and the column is NOT NULL.
NO_SESSION = "declaration"


def audit(
    conn, group_id: str, session_id: str | None, mutation_type: str,
    summary: str, detail: str,
) -> None:
    # Read at call time, as `write_episode._write_audit_entry` does and for
    # its reason: the row is stamped by the process doing the writing.
    from echo_memory import __writer_version__

    conn.execute(
        """INSERT INTO public.audit_entry
               (group_id, session_id, writer_version, mutation_type, summary,
                resolution_detail)
           VALUES (%s, %s, %s, %s::public.audit_mutation_type, %s, %s)""",
        (
            group_id, session_id or NO_SESSION, __writer_version__,
            mutation_type, summary, detail,
        ),
    )


def declare(
    conn, group_id: str, relation_type: str, cardinality: str, declared_by: str,
    session_id: str | None = None,
) -> dict:
    """Declare how many values `relation_type` holds per subject in a scope.

    Returns the declaration in force, with `unchanged: True` when it was
    already there. Raises `ConflictingDeclaration` or `LiveConflicts`, both
    `CardinalityError`, and writes nothing when it does.
    """
    if cardinality not in CARDINALITIES:
        raise CardinalityError(
            f"cardinality must be one of {list(CARDINALITIES)}, got {cardinality!r}"
        )
    if not isinstance(relation_type, str) or not relation_type.strip():
        raise CardinalityError(
            f"relation_type must be a non-empty string, got {relation_type!r}"
        )
    if not declared_by:
        # The same rule `_create_edge` holds a fact to. The first question
        # about a fact a declaration retired is who made the declaration.
        raise CardinalityError(
            f"refusing to record a declaration with no declared_by (got {declared_by!r})"
        )

    with conn.transaction():
        # The lock `write_episode` and `merge` take, with the same key.
        #
        # A declaration decides what the next write retires, and the check
        # below that no subject holds two live values is a read followed by
        # a write. Without the lock a writer could add the second value
        # between the two, and the scope would be declared single over data
        # that is not.
        #
        # Transaction scoped, so it is taken here, lexically inside the
        # transaction, rather than in a helper: on an autocommit connection
        # a lock taken outside one is acquired and released by its own
        # statement and holds nothing. And first, for the reason merge.py
        # gives: a holder that takes anything else first can wait on a
        # writer that is waiting on it.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{group_id}",)
        )

        current = existing(conn, group_id, relation_type)
        if current is not None:
            if current["cardinality"] != cardinality:
                raise ConflictingDeclaration(relation_type, cardinality, current)
            return {**current, "unchanged": True}

        # A cardinality is declared on a slot's canonical name. Declared on
        # an alias it would govern nothing, because a write resolves the
        # alias before it reads this table, and the caller would believe a
        # relation single-valued that is not.
        canonical = relation_alias.canonical_in_db(conn, group_id, relation_type)
        if canonical is not None:
            raise CardinalityError(
                f"{relation_type!r} is declared another name for {canonical!r} "
                f"in this scope, and a cardinality is declared on {canonical!r}. "
                f"Declare {canonical!r} instead."
            )

        if cardinality == SINGLE:
            names = relation_alias.slot_names(
                relation_alias.aliases(conn, group_id), relation_type
            )
            conflicts, n_subjects = live_conflicts(conn, group_id, names)
            if n_subjects:
                raise LiveConflicts(relation_type, conflicts, n_subjects)

        conn.execute(
            """INSERT INTO public.relation_cardinality
                   (group_id, relation_type, cardinality, declared_by)
               VALUES (%s, %s, %s, %s)""",
            (group_id, relation_type, cardinality, declared_by),
        )
        declared = existing(conn, group_id, relation_type)
        # The row was inserted two statements ago in this transaction, so it
        # is there; this says so to the type checker rather than letting
        # `{**None}` fail at runtime if that ever stops being true.
        if declared is None:
            raise RuntimeError(
                f"declared {relation_type!r} in {group_id!r} but cannot read it back"
            )
        # In the same transaction as the row, so there is never a
        # declaration the audit trail does not know about. Only a NEW
        # declaration gets one: a repeat changed nothing and a refusal
        # changed nothing, and a log of things that did not happen buries
        # the one that did.
        audit(
            conn, group_id, session_id, "relation_declared",
            f"declared {relation_type!r} {cardinality}-valued in this scope",
            f"declared by {declared_by!r}"
            + (
                "; from now on a new value of it retires the value it replaces"
                if cardinality == SINGLE else ""
            ),
        )
    return {**declared, "unchanged": False}


def revoke(
    conn, group_id: str, relation_type: str, revoked_by: str,
    session_id: str | None = None,
) -> dict:
    """Take a declaration back, returning the relation to undeclared.

    From then on a write to it behaves as it did before anything was
    declared: a new value does not retire the old one.

    It does NOT bring back anything the declaration retired. Those facts
    stay closed, readable through `as_of`, `include_superseded` and the
    audit log, and are not made current again. The store cannot tell a
    value retired by a wrong declaration from one retired by a right one,
    so undoing them would be a guess about which facts are true; a caller
    who knows writes the value again.

    Raises `CardinalityError` when the relation is not declared. Returns
    the declaration that was removed, under `was`.
    """
    if not revoked_by:
        raise CardinalityError(
            f"refusing to revoke a declaration with no revoked_by (got {revoked_by!r})"
        )
    with conn.transaction():
        # The scope's write lock, first, for the reasons `declare` gives. A
        # write that read the declaration a statement ago must finish under
        # it or start after it is gone, not straddle the two.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{group_id}",)
        )
        current = existing(conn, group_id, relation_type)
        if current is None:
            raise CardinalityError(
                f"{relation_type!r} is not declared in this scope, so there is "
                f"nothing to revoke"
            )
        conn.execute(
            """DELETE FROM public.relation_cardinality
                WHERE group_id = %s AND relation_type = %s""",
            (group_id, relation_type),
        )
        # The only record, once the row is gone, that this relation was ever
        # declared: by whom, when, as what, and who took it back.
        audit(
            conn, group_id, session_id, "relation_revoked",
            f"revoked the declaration of {relation_type!r} as "
            f"{current['cardinality']}-valued; it is undeclared again",
            f"revoked by {revoked_by!r}; it had been declared by "
            f"{current['declared_by']!r} at {current['declared_at']}. Facts "
            f"already retired under it stay retired",
        )
    return {"revoked": True, "relation_type": relation_type, "was": current}


def single_relations(conn, group_id: str) -> frozenset[str]:
    """The relations declared single-valued in this scope.

    One indexed read by primary key prefix. `write_episode` calls it once per
    episode, inside the scope's lock, so a declaration cannot land between
    this read and the writes that depend on it.
    """
    rows = conn.execute(
        """SELECT relation_type FROM public.relation_cardinality
            WHERE group_id = %s AND cardinality = %s""",
        (group_id, SINGLE),
    ).fetchall()
    return frozenset(r[0] for r in rows)


def declarations(conn, group_id: str) -> list[dict]:
    """Every declaration in a scope, by relation name."""
    rows = conn.execute(
        """SELECT relation_type, cardinality, declared_by, declared_at
             FROM public.relation_cardinality
            WHERE group_id = %s
            ORDER BY relation_type""",
        (group_id,),
    ).fetchall()
    return [
        {
            "relation_type": r[0], "cardinality": r[1], "declared_by": r[2],
            "declared_at": r[3].isoformat(),
        }
        for r in rows
    ]
