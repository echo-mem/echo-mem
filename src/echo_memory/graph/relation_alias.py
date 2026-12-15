"""Which relation names are the same slot, per scope, as declared.

A declaration of `single` (`graph/cardinality.py`) retires a subject's old
value when a new one is written under the same relation name. The name is
free text chosen by the calling model, and #298 measured how often a writer
reuses it for the same slot: 0.190. The correction - the write supersession
exists for - is the one most likely to arrive under a new name.

So a writer can say two names are one slot: `alias` is another name for
`canonical`. From then on the single-valued key reads through the alias, and
a value written under either name competes with a live value under the
other. Nothing is renamed: a fact keeps the name it was written with.

## The contract

- One step deep. A canonical is never an alias and an alias is never a
  canonical. Declaring `a -> b` when `b -> c` exists is refused and says to
  declare `a -> c`; declaring `a -> b` when something already points at `a`
  is refused. A reader resolves a name with one lookup and never a chain.
- One canonical per alias. Repeating a declaration is a no-op and says so;
  giving an alias a different canonical is refused, naming who declared the
  existing one and when, for `cardinality.declare`'s reason: a change of
  what later writes retire must not look like a repeat.
- Cardinality is declared on the canonical only. An alias that has its own
  declaration is refused, because that declaration would stop governing
  anything without anyone deciding so; and `cardinality.declare` refuses a
  name that is an alias, naming its canonical.
- Over a single-valued canonical, an alias is refused while any subject
  would hold two live values of the joined slot, and the refusal lists them,
  for the reason `cardinality.declare` refuses `single` over such data.
- Revoking is an operator's act (`echo-memory relation unalias`) and no MCP
  tool reaches it. Like revoking a declaration, it changes what later
  writes do and un-retires nothing.
- Both acts are audited, `relation_aliased` and `relation_unaliased`.
"""

from __future__ import annotations

from echo_memory.graph import cardinality


class AliasError(Exception):
    """The alias cannot be declared, and why."""


class ConflictingAlias(AliasError):
    """The alias already names a different canonical."""

    def __init__(self, alias: str, wanted: str, existing: dict):
        self.existing = existing
        super().__init__(
            f"{alias!r} is already declared another name for "
            f"{existing['canonical']!r} in this scope, by "
            f"{existing['declared_by']!r} at {existing['declared_at']}. It "
            f"cannot also name {wanted!r}: that would change which facts a "
            f"write retires."
        )


class AliasLiveConflicts(AliasError):
    """Joining the two names would leave subjects with two live values."""

    def __init__(
        self, alias: str, canonical: str, conflicts: list[dict], n_subjects: int,
    ):
        self.conflicts = conflicts
        self.n_subjects = n_subjects
        shown = "; ".join(
            f"{c['subject']} ({', '.join(v['value'] for v in c['values'])})"
            for c in conflicts
        )
        more = n_subjects - len(conflicts)
        super().__init__(
            f"cannot declare {alias!r} another name for single-valued "
            f"{canonical!r}: {n_subjects} subject(s) in this scope would hold "
            f"more than one live value of it: {shown}"
            + (f"; and {more} more" if more > 0 else "")
            + ". Nothing was declared, and no fact was changed."
        )


def _row(conn, group_id: str, alias: str) -> dict | None:
    row = conn.execute(
        """SELECT canonical, declared_by, declared_at
             FROM public.relation_alias
            WHERE group_id = %s AND alias = %s""",
        (group_id, alias),
    ).fetchone()
    if row is None:
        return None
    return {
        "alias": alias, "canonical": row[0], "declared_by": row[1],
        "declared_at": row[2].isoformat(),
    }


def aliases(conn, group_id: str) -> dict[str, str]:
    """Every alias in a scope, mapped to its canonical.

    One read by primary key prefix. `write_episode` calls it once per
    episode, inside the scope's lock, beside `cardinality.single_relations`.
    """
    rows = conn.execute(
        "SELECT alias, canonical FROM public.relation_alias WHERE group_id = %s",
        (group_id,),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def canonical_of(alias_map: dict[str, str], relation_type: str) -> str:
    """The slot a name belongs to: its canonical, or itself."""
    return alias_map.get(relation_type, relation_type)


def slot_names(alias_map: dict[str, str], canonical: str) -> list[str]:
    """Every name in a slot, canonical first and then aliases by name.

    Sorted, so a query built from it is the same statement every time.
    """
    return [canonical] + sorted(a for a, c in alias_map.items() if c == canonical)


def canonical_in_db(conn, group_id: str, relation_type: str) -> str | None:
    """The canonical a name is an alias for, or None if it is not one."""
    row = _row(conn, group_id, relation_type)
    return None if row is None else row["canonical"]


def declare(
    conn, group_id: str, alias: str, canonical: str, declared_by: str,
    session_id: str | None = None,
) -> dict:
    """Declare `alias` another name for `canonical` in a scope.

    Returns the alias in force, with `unchanged: True` when it was already
    there. Raises an `AliasError` and writes nothing when it is refused.
    """
    for label, value in (("alias", alias), ("canonical", canonical)):
        if not isinstance(value, str) or not value.strip():
            raise AliasError(f"{label} must be a non-empty string, got {value!r}")
    if alias == canonical:
        raise AliasError(f"{alias!r} cannot be an alias of itself")
    if not declared_by:
        raise AliasError(
            f"refusing to record an alias with no declared_by (got {declared_by!r})"
        )

    with conn.transaction():
        # The scope's write lock, first, for `cardinality.declare`'s reasons:
        # the live-conflict check below is a read followed by a write, and a
        # write that read the alias map must finish under it or start after.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{group_id}",)
        )

        existing = _row(conn, group_id, alias)
        if existing is not None:
            if existing["canonical"] != canonical:
                raise ConflictingAlias(alias, canonical, existing)
            return {**existing, "unchanged": True}

        above = _row(conn, group_id, canonical)
        if above is not None:
            raise AliasError(
                f"{canonical!r} is itself another name for "
                f"{above['canonical']!r} in this scope. Declare {alias!r} an "
                f"alias of {above['canonical']!r} instead."
            )
        below = conn.execute(
            """SELECT alias FROM public.relation_alias
                WHERE group_id = %s AND canonical = %s
                ORDER BY alias LIMIT 1""",
            (group_id, alias),
        ).fetchone()
        if below is not None:
            raise AliasError(
                f"{alias!r} is already the name other names point at "
                f"(for one, {below[0]!r}), so it cannot become an alias. "
                f"Declare {canonical!r} an alias of {alias!r} instead."
            )
        own = cardinality.existing(conn, group_id, alias)
        if own is not None:
            raise AliasError(
                f"{alias!r} is declared {own['cardinality']}-valued in its own "
                f"right, by {own['declared_by']!r} at {own['declared_at']}. "
                f"An alias takes its canonical's declaration, so that one "
                f"would stop applying. An operator can revoke it first "
                f"(`echo-memory relation revoke {alias}`)."
            )

        governing = cardinality.existing(conn, group_id, canonical)
        if governing is not None and governing["cardinality"] == cardinality.SINGLE:
            names = slot_names(aliases(conn, group_id), canonical) + [alias]
            conflicts, n_subjects = cardinality.live_conflicts(
                conn, group_id, names
            )
            if n_subjects:
                raise AliasLiveConflicts(alias, canonical, conflicts, n_subjects)

        conn.execute(
            """INSERT INTO public.relation_alias
                   (group_id, alias, canonical, declared_by)
               VALUES (%s, %s, %s, %s)""",
            (group_id, alias, canonical, declared_by),
        )
        declared = _row(conn, group_id, alias)
        if declared is None:
            raise RuntimeError(
                f"declared alias {alias!r} in {group_id!r} but cannot read it back"
            )
        cardinality.audit(
            conn, group_id, session_id, "relation_aliased",
            f"declared {alias!r} another name for {canonical!r} in this scope",
            f"declared by {declared_by!r}"
            + (
                f"; {canonical!r} is single-valued, so from now on a value "
                f"under either name retires the value under the other"
                if governing is not None
                and governing["cardinality"] == cardinality.SINGLE
                else ""
            ),
        )
    return {**declared, "unchanged": False}


def revoke(
    conn, group_id: str, alias: str, revoked_by: str,
    session_id: str | None = None,
) -> dict:
    """Take an alias back, so the name is its own slot again.

    Un-retires nothing, for the reason `cardinality.revoke` gives.
    """
    if not revoked_by:
        raise AliasError(
            f"refusing to revoke an alias with no revoked_by (got {revoked_by!r})"
        )
    with conn.transaction():
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"episode|{group_id}",)
        )
        existing = _row(conn, group_id, alias)
        if existing is None:
            raise AliasError(
                f"{alias!r} is not an alias in this scope, so there is nothing "
                f"to revoke"
            )
        conn.execute(
            "DELETE FROM public.relation_alias WHERE group_id = %s AND alias = %s",
            (group_id, alias),
        )
        cardinality.audit(
            conn, group_id, session_id, "relation_unaliased",
            f"revoked {alias!r} as another name for {existing['canonical']!r}; "
            f"it is its own slot again",
            f"revoked by {revoked_by!r}; it had been declared by "
            f"{existing['declared_by']!r} at {existing['declared_at']}. Facts "
            f"already retired under it stay retired",
        )
    return {"revoked": True, "alias": alias, "was": existing}


def declared_aliases(conn, group_id: str) -> list[dict]:
    """Every alias in a scope, by canonical and then alias."""
    rows = conn.execute(
        """SELECT alias, canonical, declared_by, declared_at
             FROM public.relation_alias
            WHERE group_id = %s
            ORDER BY canonical, alias""",
        (group_id,),
    ).fetchall()
    return [
        {
            "alias": r[0], "canonical": r[1], "declared_by": r[2],
            "declared_at": r[3].isoformat(),
        }
        for r in rows
    ]
