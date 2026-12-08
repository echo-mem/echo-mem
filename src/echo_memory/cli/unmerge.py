"""echo-memory unmerge: take back an alias a node should never have absorbed.

A confirmed `resolved_to` does two things, and the second is easy to miss. It
points this episode's facts at the named node, and it appends the mention to
that node's aliases - so the node now answers to both names. That is what makes
a misdirected resolution a merge rather than a misfiled fact: two distinct
entities become one node, which is criterion 6's third bar word for word.

Both of this store's confirmed bad merges are still live for exactly that
reason. On 2026-09-02 the misdirected edges were found and deleted, and the
aliases were not, so 'node_embedding table' has answered to 'Eigon billing
profile' and 'AGE graphid column type' to 'Eigon GST tax rule' ever since.
_exact_match checks aliases, so every later mention of those names has been one
retired node away from resolving onto an embedding table's lesson.

Deleting the edges was the visible half of the cleanup and doing it by hand is
why the other half was missed. This is the other half, as a command, so the
next person does not have to know that aliases exist to finish the job.

Still on AGE, reads and writes both, and that pairing is the reason. Every
statement here is part of a read-modify-write: it reads ids or values out of
the graph and writes them back in the same transaction. A read from
`public.graph_edge` feeding a write to AGE would act on whatever the mirror
last saw, so anything written to AGE since the last reconcile would be
decided against stale input. A read-modify-write reads the half it writes.
These move when the writes do, in the change that drops the extension. See
`exchange/importer._record_origin` for the same note at the smallest case.
"""


from echo_memory.graph import epoch as graph_epoch


class UnmergeError(Exception):
    pass


def foreign_aliases(conn, group_id: str) -> list[dict]:
    """Nodes carrying an alias that is another node's name.

    The signature of an absorbed entity: the same string exists in this scope
    both as a node in its own right and as somebody else's alias. That is not
    proof - a genuine duplicate pair can look the same on the way to being
    merged properly - which is why this lists and does not act.
    """
    nodes = conn.execute(
        """SELECT node_id::text, name, aliases
             FROM public.graph_node WHERE group_id = %s""",
        (group_id,),
    ).fetchall()

    names = {name.lower(): node_id for node_id, name, _ in nodes}
    found = []
    for node_id, name, aliases in nodes:
        for alias in aliases:
            owner = names.get(alias.lower())
            # An alias equal to the node's own name is how a node records
            # itself; only an alias owned by a DIFFERENT node is a merge.
            if owner is not None and owner != node_id:
                found.append({
                    "node_id": node_id, "name": name,
                    "alias": alias, "alias_owner_id": owner,
                })
    return sorted(found, key=lambda f: f["name"])


def unmerge(conn, group_id: str, session_id: str, node_id: str, alias: str) -> dict:
    """Remove one alias from one node, and say so in the audit log.

    Audited as `entity_resolved` because that is the mutation being undone and
    the log's job is to let someone reconstruct how an entity's identity got to
    where it is. A repair that leaves no trace is how the first half of this
    cleanup came to look complete.
    """
    # One transaction. `infra/db.connect` is autocommit, so without this the
    # write below commits and the epoch bump is a separate transaction that
    # may not happen. A reader would then hold a CSR that claims to match a
    # store this has already changed - a wrong answer, not a slow one. The
    # bump used to be inside `mirror.reconcile`, in the same statement
    # sequence as the write, which is what made it safe before.
    with conn.transaction():
        try:
            wanted = int(node_id)
        except (TypeError, ValueError) as e:
            raise UnmergeError(f"{node_id!r} is not a node id") from e

        # FOR UPDATE, because removing one alias is a read-modify-write on
        # the array: this reads the list, drops one entry and writes the rest
        # back. Two unmerges against one node would otherwise both read the
        # same list and the second would restore the alias the first removed.
        # It needs the transaction above to mean anything, which is the other
        # half of why that transaction is here.
        row = conn.execute(
            """SELECT name, aliases FROM public.graph_node
                WHERE node_id = %s::bigint AND group_id = %s
                FOR UPDATE""",
            (wanted, group_id),
        ).fetchone()
        if row is None:
            raise UnmergeError(f"node {node_id} is not a node in this scope")

        name, aliases = row[0], list(row[1])
        remaining = [a for a in aliases if a.lower() != alias.lower()]
        if len(remaining) == len(aliases):
            raise UnmergeError(f"node {node_id} ({name}) has no alias {alias!r}")
        if alias.lower() == name.lower():
            # Removing a node's own name from its aliases would leave it unable to
            # match itself, which is a different and worse kind of broken.
            raise UnmergeError(f"{alias!r} is node {node_id}'s own name, not an absorbed alias")

        conn.execute(
            """UPDATE public.graph_node SET aliases = %s::text[]
                WHERE node_id = %s::bigint AND group_id = %s""",
            (remaining, wanted, group_id),
        )
        # A node's aliases are not in the CSR, but the epoch describes the tables
        # rather than any one structure projected from them, and an alias change
        # is a change to `graph_node`.
        graph_epoch.bump_epoch(conn, group_id)

        conn.execute(
            """INSERT INTO public.audit_entry
                   (group_id, session_id, mutation_type, affected_node_id, summary,
                    resolution_detail)
               VALUES (%s, %s, 'entity_resolved', %s::bigint, %s, %s)""",
            (
                group_id, session_id, node_id,
                f"unmerged alias {alias!r} from {name!r}",
                f"alias {alias!r} removed: it names a different entity in this scope",
            ),
        )
        return {"node_id": node_id, "name": name, "alias": alias, "aliases_left": remaining}


def render_foreign_aliases(scope: str, found: list[dict]) -> str:
    if not found:
        return f"No node in {scope} answers to another node's name.\n"

    lines = [f"Nodes in {scope} carrying another node's name as an alias:", ""]
    for f in found:
        lines.append(
            f"  {f['name']} [{f['node_id']}]  answers to  {f['alias']!r}  "
            f"which is node {f['alias_owner_id']}"
        )
    lines += [
        "",
        "Each of these is two entities sharing one node. _exact_match checks",
        "aliases, so a mention of the alias can resolve onto the wrong node.",
        "Confirm each one is wrong before undoing it - a genuine duplicate pair",
        "on its way to being merged properly looks the same from here:",
        f"  echo-memory --scope {scope} unmerge --node <id> --alias <name>",
    ]
    return "\n".join(lines) + "\n"


def run(args, config, conn) -> int:
    group_id = config.group_id(args.scope)
    if not (args.node and args.alias):
        print(render_foreign_aliases(args.scope, foreign_aliases(conn, group_id)), end="")
        return 0 if args.list_aliases else 1
    try:
        result = unmerge(conn, group_id, args.session_id or "cli", args.node, args.alias)
    except UnmergeError as e:
        print(f"error: {e}")
        return 1
    print(
        f"Removed alias {result['alias']!r} from {result['name']!r} "
        f"({len(result['aliases_left'])} alias(es) left)."
    )
    return 0
