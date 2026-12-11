"""the graph stops being an extension and becomes two tables

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-08

Nothing in this engine reads or writes Apache AGE any more. The writers write
`public.graph_node` and `public.graph_edge` directly, ids come from the two
sequences 0045 created, and `erasure` - the last reader to move, because an
erasure must read whatever is authoritative - reads the same tables as
everything else. What is left of AGE is an installed extension holding two
empty label tables and a catalogue.

## Why this is safe to run, and what proved it

The question is not whether the readers work; the whole branch is tests for
that. It is whether AGE holds anything the tables do not, because this
migration destroys the label tables and there is no second copy afterwards.

`tests/integration/test_the_mirror_is_lossless.py` answered it before the
writers moved. It asked the database for `keys(n)` over both labels and
compared the result against a total mapping of property to column, in both
directions, with a fixture that wrote through every path that creates or
changes a property - an episode, a supersession, an alias, a causal hint and
the provenance keys an import adds. Every key landed in a column. It was
verified by setting an unmirrored property and watching it fail, and it was
deleted with the mirror it described.

## What goes with the extension

`fact_id_idx` was added by 0044 so the mirror could look a fact up by id
without scanning every fact in the deployment. It indexes an AGE label table,
so it goes here rather than being left behind as an index on nothing.

The graph-wide write gate goes too, in the same change and for the same
reason, but it is removed in code rather than here - see
`infra/graphlock.py`. It existed because AGE's label catalogue is per graph,
so two writers in two scopes took different per-scope locks and still met
inside AGE. Two writers against two scopes of `graph_node` and `graph_edge`
meet at row level and nowhere else.

## Downgrade

It restores exactly what it removed, which is an empty graph.

The first draft of this migration refused to downgrade, on the grounds that
`CREATE EXTENSION age` would hand back an empty graph rather than the one
that was there. That reasoning ignored the guard directly above: the upgrade
REFUSES to run unless both label tables are already empty, so an empty graph
is precisely what was there. The refusal was protecting against a data loss
its own precondition makes impossible, and it broke every test teardown,
which is how it was found.

What a downgrade cannot do is make the writers write AGE again. It restores
the schema, not a system of record, and anything written since this ran lives
in `graph_node` and `graph_edge` where the code expects it.
"""

from __future__ import annotations

from alembic import op

from echo_memory.infra.db import GRAPH_NAME as GRAPH

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Refuse rather than destroy, if anything is still in there. A store that
    # reaches this with rows in a label table has a writer this branch did
    # not move, and dropping the extension would take those facts with it.
    op.execute(
        f"""
        DO $$
        DECLARE
            n bigint;
            e bigint;
        BEGIN
            IF to_regclass('{GRAPH}."Node"') IS NULL THEN
                RETURN;
            END IF;
            -- Content, not just the id.
            --
            -- The previous version checked that every AGE id had SOME row in
            -- the relational table. Presence of the id was the whole test,
            -- which assumes the mirror is faithful - and a faithful mirror
            -- is what this guard exists to verify rather than assume.
            --
            -- The case that matters is t_invalid. A retraction is an UPDATE,
            -- not an insert: the edge keeps its id. An AGE edge retracted
            -- after its mirror row was written satisfies an id-only check,
            -- so the guard would pass and CASCADE would destroy the only
            -- copy recording the retraction, leaving the mirror row reading
            -- as live. For a store whose subject is retraction correctness,
            -- a retracted fact coming back live - with a migration that said
            -- it was safe - is the worst available outcome.
            --
            -- group_id is in the join for the same reason: ids are global,
            -- so a mirror row written under the wrong scope satisfies a
            -- match on id alone.
            --
            -- OPERATOR(ag_catalog.->>) and ::ag_catalog.agtype are spelled
            -- out rather than relying on a search_path, the way
            -- graph/mirror.py did. A migration that needs ag_catalog on the
            -- path and does not set it is a defect this project has shipped
            -- three times.
            EXECUTE $q$
                SELECT count(*) FROM echo_memory."Node" n
                 WHERE NOT EXISTS (
                     SELECT 1 FROM public.graph_node g
                      WHERE g.node_id = n.id::text::bigint
                        AND g.group_id IS NOT DISTINCT FROM
                            (n.properties OPERATOR(ag_catalog.->>)
                             '"group_id"'::ag_catalog.agtype)
                        AND g.name IS NOT DISTINCT FROM
                            (n.properties OPERATOR(ag_catalog.->>)
                             '"name"'::ag_catalog.agtype))
            $q$ INTO n;
            EXECUTE $q$
                SELECT count(*) FROM echo_memory."FACT" f
                 WHERE NOT EXISTS (
                     SELECT 1 FROM public.graph_edge g
                      WHERE g.edge_id = f.id::text::bigint
                        AND g.start_id = f.start_id::text::bigint
                        AND g.end_id = f.end_id::text::bigint
                        AND g.group_id IS NOT DISTINCT FROM
                            (f.properties OPERATOR(ag_catalog.->>)
                             '"group_id"'::ag_catalog.agtype)
                        AND g.fact IS NOT DISTINCT FROM
                            (f.properties OPERATOR(ag_catalog.->>)
                             '"fact"'::ag_catalog.agtype)
                        AND g.relation_type IS NOT DISTINCT FROM
                            (f.properties OPERATOR(ag_catalog.->>)
                             '"relation_type"'::ag_catalog.agtype)
                        AND g.t_invalid IS NOT DISTINCT FROM
                            (f.properties OPERATOR(ag_catalog.->>)
                             '"t_invalid"'::ag_catalog.agtype)::bigint)
            $q$ INTO e;
            IF n > 0 OR e > 0 THEN
                RAISE EXCEPTION
                    'AGE holds % node(s) and % fact(s) that public.graph_node '
                    'and public.graph_edge do not have, or do not agree with. '
                    'Dropping the extension would destroy what only AGE knows: '
                    'a retraction recorded there and not mirrored would come '
                    'back live. Reconcile first; do not force this.',
                    n, e;
            END IF;
        END $$;
        """
    )
    op.execute(f"DROP INDEX IF EXISTS {GRAPH}.fact_id_idx")
    op.execute("DROP EXTENSION IF EXISTS age CASCADE")
    op.execute(f"DROP SCHEMA IF EXISTS {GRAPH} CASCADE")


def downgrade() -> None:
    # The same empty graph the upgrade's guard proved was there. `create_graph`
    # makes the schema and the catalogue entries; the two labels are what 0001
    # created and what every migration between here and there expects to find.
    op.execute("CREATE EXTENSION IF NOT EXISTS age")
    op.execute('SET search_path = ag_catalog, "$user", public')
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM ag_catalog.ag_graph WHERE name = '{GRAPH}'
            ) THEN
                PERFORM ag_catalog.create_graph('{GRAPH}');
                PERFORM ag_catalog.create_vlabel('{GRAPH}', 'Node');
                PERFORM ag_catalog.create_elabel('{GRAPH}', 'FACT');
            END IF;
        END $$;
        """
    )
