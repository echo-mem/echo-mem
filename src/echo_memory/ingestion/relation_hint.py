"""Tell a writer which relation names a subject already carries.

Supersession keys on (subject, relation name), and the name is free text
chosen by the calling model. Measured on the maintainer's store (#298):
of the subject slots holding two or more facts, 0.190 used one relation
name throughout, and in every single-valued cluster found the later fact,
the one correcting the earlier, was the one that changed the name
(`stale_on` then `now_current_on`). A declaration of `single` cannot fire on
a name nobody reuses, and a writer that does not know the existing name
cannot reuse it either.

So the moment a write puts a relation name on a subject that has never
carried it, and the subject already holds other live facts, the response
says what those other names are. Per subject, so it is a handful of names
rather than the 582 a whole scope holds, and only on that first use of a
name, so a writer that is already consistent never sees one.

## What it is not

It is advice. It changes nothing that was stored, it is computed after the
episode commits, and any failure producing it is swallowed: a write that
landed must not be reported as failed because its advice could not be read.
It calls no model and guesses nothing about which name is the same slot;
that judgement stays with the caller, which has the sentence in hand.

It reads the source end only, because that is the end `single` keys on
(`graph/cardinality.py`). A name new to the target is not reported.
"""

from __future__ import annotations

from echo_memory.graph import relation_alias

#: Subjects reported per episode. A bulk import touching hundreds of subjects
#: would otherwise return hundreds of hints; the first few say the same thing.
MAX_HINTS = 5

#: Existing names listed per subject, most recently written first. The count
#: of all of them is always given beside the listing.
MAX_NAMES = 5


def _names_on(conn, group_id: str, node_id: str, exclude: list[str]) -> list[tuple]:
    """Every relation name on a subject's outgoing edges, outside `exclude`.

    `(relation_type, live_count, last_written)`, where the last two count
    only live facts and are 0 and None for a name the subject carried once
    and no longer does. Unordered: the caller orders in Python, with a total
    key, so there is no ORDER BY here to tie.
    """
    return conn.execute(
        """SELECT relation_type,
                  count(*) FILTER (WHERE t_invalid IS NULL),
                  max(t_created) FILTER (WHERE t_invalid IS NULL)
             FROM public.graph_edge
            WHERE group_id = %s
              AND start_id = %s::bigint
              AND NOT (edge_id = ANY(%s::bigint[]))
            GROUP BY relation_type""",
        (group_id, node_id, exclude),
    ).fetchall()


def relation_hints(
    conn, group_id: str, created: list[tuple[str, str, str, str]]
) -> list[dict]:
    """Hints for the facts an episode just created.

    `created` is `(edge_id, source_node_id, source_name, relation_type)` for
    each fact the episode wrote, in write order. Every fact the episode
    wrote is excluded from the comparison, so two facts written together on
    a new subject do not hint at each other.

    One hint per (subject, new name), at most MAX_HINTS:

        {"subject": "Alice", "relation_type": "works_at",
         "existing": [{"relation_type": "employed_by", "facts": 1}, ...],
         "existing_count": 3}

    A name counts as known to a subject if any of its facts ever carried
    it, live or retired: a name that was used and later superseded is
    still the subject's name for that slot. So does any name declared the
    same slot (`graph/relation_alias.py`): a writer that used an alias of
    a name the subject carries has already said they are one.
    """
    exclude = [edge_id for edge_id, _, _, _ in created]
    alias_map = relation_alias.aliases(conn, group_id)
    hints: list[dict] = []
    seen: set[tuple[str, str]] = set()
    names_by_node: dict[str, list[tuple]] = {}
    for _, node_id, subject, relation in created:
        if len(hints) >= MAX_HINTS:
            break
        if (node_id, relation) in seen:
            continue
        seen.add((node_id, relation))
        if node_id not in names_by_node:
            names_by_node[node_id] = _names_on(conn, group_id, node_id, exclude)
        rows = names_by_node[node_id]
        slot = relation_alias.canonical_of(alias_map, relation)
        if any(
            relation_alias.canonical_of(alias_map, name) == slot
            for name, _, _ in rows
        ):
            continue
        live = [(name, n, last) for name, n, last in rows if n]
        if not live:
            continue
        # Most recently written first, then by name: a total order, so the
        # same store gives the same listing every time.
        live.sort(key=lambda r: (-int(r[2]), r[0]))
        hints.append({
            "subject": subject,
            "relation_type": relation,
            "existing": [
                {"relation_type": name, "facts": int(n)}
                for name, n, _ in live[:MAX_NAMES]
            ],
            "existing_count": len(live),
        })
    return hints


#: Said once per response, not once per hint.
GUIDANCE = (
    "these subjects already carry the relation names listed, and this write "
    "used a new one. If the new fact is a later value of one of those, write "
    "it under that existing name next time, or call alias_relation to "
    "declare the new name another name for it: a changed value only "
    "replaces the old one when the names are the same slot."
)
