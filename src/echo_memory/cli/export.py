"""echo-memory export --out <path>: markdown export of a scope's memory
(see the CEO plan's scope decision #5). One file per node with its
resolved aliases and active outgoing edges, plus a top-level index."""

import re
from pathlib import Path

from echo_memory.graph import cardinality


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "node"


def _fetch_nodes(conn, group_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT node_id::text, name, type, aliases
             FROM public.graph_node
            WHERE group_id = %s""",
        (group_id,),
    ).fetchall()
    # `aliases` is text[] and arrives as a Python list. It was an agtype
    # array that needed json.loads(str(...)) and a None guard; the column is
    # NOT NULL DEFAULT '{}', so neither is left.
    return [
        {"id": node_id, "name": name, "type": type_, "aliases": list(aliases)}
        for node_id, name, type_, aliases in rows
    ]


def _fetch_active_edges(conn, group_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT start_id::text, relation_type, fact, confidence
             FROM public.graph_edge
            WHERE group_id = %s AND t_invalid IS NULL""",
        (group_id,),
    ).fetchall()
    return [
        {
            "source_id": source_id,
            "relation_type": relation_type,
            "fact": fact,
            "confidence": confidence,
        }
        for source_id, relation_type, fact, confidence in rows
    ]


def _render_node_markdown(node: dict, edges: list[dict]) -> str:
    lines = [f"# {node['name']}", "", f"**Type:** {node['type']}"]
    if node["aliases"]:
        lines += ["", "**Aliases:** " + ", ".join(node["aliases"])]
    lines += ["", "## Facts", ""]
    if not edges:
        lines.append("_(no active facts)_")
    else:
        lines += [f"- {e['relation_type']}: {e['fact']} ({e['confidence']})" for e in edges]
    return "\n".join(lines) + "\n"


def _render_index_markdown(
    group_id: str, nodes: list[dict], filenames: dict[str, str],
    declarations: list[dict] | None = None,
) -> str:
    lines = [f"# Echo Memory export: {group_id}", "", "## Nodes", ""]
    for node in sorted(nodes, key=lambda n: n["name"].lower()):
        lines.append(f"- [{node['name']}]({filenames[node['id']]})")
    # Which relations this scope declared single-valued. Without it an export
    # shows one employer per person and no reason why: the retired values are
    # not exported (only active facts are), so the declaration is the only
    # thing on the page saying the absence is a rule rather than a gap.
    # Omitted entirely when nothing is declared, which is every scope that
    # predates the table.
    if declarations:
        lines += ["", "## Declared relations", ""]
        for d in declarations:
            lines.append(
                f"- `{d['relation_type']}`: {d['cardinality']}-valued, declared by "
                f"{d['declared_by']} at {d['declared_at']}"
            )
    return "\n".join(lines) + "\n"


def _assign_filenames(nodes: list[dict]) -> dict[str, str]:
    """Slugified filenames, disambiguated on collision (two nodes named the
    same thing is rare but not impossible: distinct nodes, same surface
    text, e.g. before entity resolution catches it)."""
    filenames = {}
    seen: dict[str, int] = {}
    for node in nodes:
        slug = _slugify(node["name"])
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        filenames[node["id"]] = f"{slug}.md" if count == 0 else f"{slug}-{count}.md"
    return filenames


def export_group(conn, group_id: str, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    nodes = _fetch_nodes(conn, group_id)
    edges = _fetch_active_edges(conn, group_id)

    edges_by_source: dict[str, list[dict]] = {}
    for e in edges:
        edges_by_source.setdefault(e["source_id"], []).append(e)

    filenames = _assign_filenames(nodes)
    for node in nodes:
        content = _render_node_markdown(node, edges_by_source.get(node["id"], []))
        (out_dir / filenames[node["id"]]).write_text(content)

    (out_dir / "index.md").write_text(
        _render_index_markdown(
            group_id, nodes, filenames, cardinality.declarations(conn, group_id)
        )
    )

    return {"n_nodes": len(nodes), "n_facts": len(edges), "out_dir": str(out_dir)}
