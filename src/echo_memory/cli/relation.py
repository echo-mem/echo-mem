"""echo-memory relation: see and take back cardinality declarations.

    echo-memory --scope shared relation list
    echo-memory --scope shared relation revoke employed_by
    echo-memory --scope shared relation aliases
    echo-memory --scope shared relation unalias now_current_on

A declaration (`graph/cardinality.py`) says a relation holds one value per
subject, and from then on a new value retires the old one. An agent makes one
through the `declare_relation` MCP tool. Nothing an agent can call takes one
back, and that is deliberate: `declare` refuses to flip a declaration because
flipping it changes what every later write retires, and a tool that revoked
would be the same flip in two calls, reachable from any text an agent reads.

So the undo is here, for a person. It is the remedy for the case the MCP tool
cannot protect against: a relation declared single that is not, by a model
that guessed or by text that told it to.

What it does not do is stated before it does anything, because it is the
thing an operator reaching for this command most wants: it does NOT bring
back the facts the declaration already retired. They stay closed and
readable; the store cannot tell which of them a correct declaration would
have retired anyway. `relation list` shows how many there are, and
`get_audit_log` names each.

Aliases (`graph/relation_alias.py`) are the same shape: an agent declares one
through `alias_relation`, and only a person takes one back, here, with
`unalias`. It un-retires nothing either.
"""

from __future__ import annotations

import getpass

from echo_memory.graph import cardinality, relation_alias


def add_parser(sub) -> None:
    """Wire `relation` into the CLI. Here rather than in `main.py` for the
    reason `exchange.add_parser` gives."""
    parser = sub.add_parser(
        "relation",
        help="list or revoke declarations that a relation holds one value at a time",
    )
    commands = parser.add_subparsers(dest="relation_command", required=True)

    commands.add_parser(
        "list", help="every relation declared in this scope, by whom, and what it has retired"
    )

    revoke = commands.add_parser(
        "revoke",
        help="return a relation to undeclared. Does not un-retire facts already retired",
    )
    revoke.add_argument("relation_type", help="the relation name, exactly as declared")
    revoke.add_argument("--session-id", metavar="ID", help="session to record in the audit log")
    revoke.add_argument(
        "--by", metavar="WHO",
        help="who is revoking it, for the audit log (default: your login name)",
    )

    commands.add_parser(
        "aliases", help="every relation name declared another name for another, in this scope"
    )

    unalias = commands.add_parser(
        "unalias",
        help="make an alias its own relation again. Does not un-retire facts already retired",
    )
    unalias.add_argument("alias", help="the alias, exactly as declared")
    unalias.add_argument("--session-id", metavar="ID", help="session to record in the audit log")
    unalias.add_argument(
        "--by", metavar="WHO",
        help="who is revoking it, for the audit log (default: your login name)",
    )


def retired_under(conn, group_id: str, relation_type: str) -> int:
    """How many facts of this relation are currently retired in the scope.

    An upper bound on what the declaration retired, not a count of it: a
    same-value rewrite retires a fact on any relation, declared or not. It
    is the number of facts a revoke will leave closed, which is the question
    the operator is asking.
    """
    return conn.execute(
        """SELECT count(*) FROM public.graph_edge
            WHERE group_id = %s AND relation_type = %s
              AND t_invalid IS NOT NULL""",
        (group_id, relation_type),
    ).fetchone()[0]


def _list(conn, group_id: str) -> int:
    declared = cardinality.declarations(conn, group_id)
    if not declared:
        print("No relation is declared in this scope. Every relation is multi-valued.")
        return 0
    for d in declared:
        print(
            f"{d['relation_type']}: {d['cardinality']}-valued, declared by "
            f"{d['declared_by']} at {d['declared_at']}; "
            f"{retired_under(conn, group_id, d['relation_type'])} retired fact(s)"
        )
    return 0


def _revoke(args, conn, group_id: str) -> int:
    retired = retired_under(conn, group_id, args.relation_type)
    try:
        result = cardinality.revoke(
            conn, group_id, args.relation_type,
            revoked_by=args.by or getpass.getuser(),
            session_id=args.session_id or "cli",
        )
    except cardinality.CardinalityError as e:
        print(f"error: {e}")
        return 1
    was = result["was"]
    print(
        f"Revoked: {args.relation_type!r} was {was['cardinality']}-valued, "
        f"declared by {was['declared_by']} at {was['declared_at']}. It is "
        f"undeclared again, so a new value no longer retires the old one."
    )
    print(
        f"Not undone: {retired} fact(s) of this relation are retired and stay "
        f"retired. Revoking changes what later writes do, not what earlier "
        f"ones did. `get_audit_log` names each; write a value again to make "
        f"it current."
    )
    return 0


def _aliases(conn, group_id: str) -> int:
    declared = relation_alias.declared_aliases(conn, group_id)
    if not declared:
        print("No alias is declared in this scope. Every relation name is its own.")
        return 0
    for d in declared:
        print(
            f"{d['alias']} -> {d['canonical']}, declared by {d['declared_by']} "
            f"at {d['declared_at']}"
        )
    return 0


def _unalias(args, conn, group_id: str) -> int:
    try:
        result = relation_alias.revoke(
            conn, group_id, args.alias,
            revoked_by=args.by or getpass.getuser(),
            session_id=args.session_id or "cli",
        )
    except relation_alias.AliasError as e:
        print(f"error: {e}")
        return 1
    was = result["was"]
    print(
        f"Revoked: {args.alias!r} was another name for {was['canonical']!r}, "
        f"declared by {was['declared_by']} at {was['declared_at']}. It is its "
        f"own relation again."
    )
    print(
        "Not undone: facts already retired through it stay retired. "
        "`get_audit_log` names each; write a value again to make it current."
    )
    return 0


def run(args, config, conn) -> int:
    group_id = config.group_id(args.scope)
    if args.relation_command == "list":
        return _list(conn, group_id)
    if args.relation_command == "aliases":
        return _aliases(conn, group_id)
    if args.relation_command == "unalias":
        return _unalias(args, conn, group_id)
    return _revoke(args, conn, group_id)
