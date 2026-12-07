"""echo-memory graph: a terminal view of a scope's memory graph (nodes and
active facts), optionally live-refreshing. Not part of the CEO plan's
accepted scope items; an observability aid for watching real usage land
after the invocation-mechanism trial began. Read-only, same connection and
scope resolution as the rest of the CLI."""

from datetime import UTC, datetime


def _fetch_nodes(conn, group_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT node_id::text, name, type
             FROM public.graph_node
            WHERE group_id = %s""",
        (group_id,),
    ).fetchall()
    return [
        {"id": node_id, "name": name, "type": type_}
        for node_id, name, type_ in rows
    ]


def _fetch_active_facts(conn, group_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT e.start_id::text, a.name, e.end_id::text, b.name,
                  e.relation_type, e.fact, e.confidence, e.t_valid
             FROM public.graph_edge e
             JOIN public.graph_node a ON a.node_id = e.start_id
             JOIN public.graph_node b ON b.node_id = e.end_id
            WHERE e.group_id = %s AND e.t_invalid IS NULL
            ORDER BY e.t_valid DESC, e.edge_id DESC""",
        (group_id,),
    ).fetchall()
    return [
        {
            "source_id": source_id,
            "source_name": source_name,
            "target_id": target_id,
            "target_name": target_name,
            "relation_type": relation_type,
            "fact": fact,
            "confidence": confidence,
            "t_valid": t_valid,
        }
        for source_id, source_name, target_id, target_name, relation_type, fact,
        confidence, t_valid in rows
    ]


def fetch_graph(conn, group_id: str) -> dict:
    return {
        "nodes": _fetch_nodes(conn, group_id),
        "facts": _fetch_active_facts(conn, group_id),
    }


def render_graph(scope: str, group_id: str, graph: dict) -> str:
    nodes, facts = graph["nodes"], graph["facts"]
    lines = [f"Echo Memory - {scope} ({group_id})", f"{len(nodes)} nodes, {len(facts)} active facts", ""]

    if not facts and not nodes:
        lines.append("(no memories recorded yet)")
        return "\n".join(lines) + "\n"

    connected_ids = {f["source_id"] for f in facts} | {f["target_id"] for f in facts}

    for f in facts:
        ts = datetime.fromtimestamp(f["t_valid"], tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
        lines.append(f"{f['source_name']} --[{f['relation_type']}]--> {f['target_name']}")
        lines.append(f'    "{f["fact"]}"  ({f["confidence"]}, {ts})')

    orphans = [n for n in nodes if n["id"] not in connected_ids]
    if orphans:
        lines += ["", "Nodes with no active facts:"]
        lines += [f"  - {n['name']} ({n['type']})" for n in sorted(orphans, key=lambda n: n["name"].lower())]

    return "\n".join(lines) + "\n"
