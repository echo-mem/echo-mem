"""the graph as ordinary tables, beside AGE rather than instead of it yet

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-03

Apache AGE stores this project's graph, and the cost of that has been paid in
the same currency every time: an index the query planner cannot reach.
Migration 0036 measured it directly - `claims_of`, which runs on every write,
plans as a sequential scan through Cypher at 3.75 ms and as an index-only scan
against the table at 0.026 ms. Same data, same question, 144x. The entity
lookup had the identical shape and was fixed the identical way, by abandoning
Cypher for raw SQL. Two of the three genuinely graph-shaped readers in the
codebase already bypass Cypher entirely.

That is the pattern: every time performance mattered, the answer was to stop
using the graph database and query its tables directly. This migration makes
that the design rather than the workaround.

## What this migration does and deliberately does not do

It creates `graph_node` and `graph_edge`, backfills them from AGE's label
tables, and stops. AGE is untouched, every existing reader keeps working, and
nothing switches over. Readers move in later changes, one subsystem at a time,
each with a parity test against the AGE answer. `DROP EXTENSION age` is a
migration that comes after all of them, not this one.

The alternative - cut over in one migration - would make the rollback for any
single broken reader "restore the database".

## Ids are preserved exactly, which is not a detail

AGE's `graphid` is an int64 underneath: 16 bits of label id and 48 bits of
sequence. `edge_id::text::bigint` round-trips it losslessly, so every node and
edge keeps the number it already has.

That matters because `fact_id` is public API. Customers hold them - they come
back from `record_recall_save`, they are what `echo-memory why <fact_id>`
takes, and they are recorded in `audit_entry.affected_edge_ids` and
`read_event.returned_fact_ids`, which are history nobody can rewrite.
Renumbering would invalidate all of it. Preserving the values means the
cutover is invisible to anything holding an id.

The sequences are set past the current maximum so new rows never collide with
a backfilled one.

## The stable edge id, which removes a live bug

AGE cannot repoint an edge's endpoints. `cli/merge.py` therefore recreates
each fact and deletes the original, and the fact's id changes. It then updates
`fact_embedding` to follow - and nothing else. `fact_attestation`,
`fact_evidence`, `fact_verification`, `causal_hint_scan`,
`audit_entry.affected_edge_ids` and `read_event.returned_fact_ids` are all
keyed on the old id and are all silently orphaned, for every fact a merge
touches. The attestation chain entry, the evidence links and the verification
history are lost while the vector follows.

Here `start_id` and `end_id` are ordinary columns. Repointing is an UPDATE and
the id does not move, so there is nothing to orphan. That is the single
strongest argument for this replacement and it is worth stating as a defect
removed rather than a feature added.

## Why some columns are jsonb rather than flattened

`provenance` is a nested map and `importer.py` replaces it wholesale with keys
this schema cannot know - `origin`, `origin_t_valid`, and whatever a future
bundle format adds. `merge.py` rebuilds an edge from whatever keys it happens
to carry, explicitly so that "a property added later moves with the fact
instead of being quietly dropped".

A fixed column set silently reverses that: any out-of-schema key is lost at
the first merge. So the properties that are read by name get columns, and
`provenance` and `extra` keep the open shape the code relies on. The promoted
`provenance ->> 'session_id'` path gets an index because `reattribute.py`
matches on it.

## The constraint that replaces a hot-path query

`write_episode._find_active_edge` asks whether a live edge already exists for
`(group_id, start, end, relation_type)` on every write. In AGE that is a scan.
Here it is a partial unique index over `t_invalid IS NULL`, which both answers
the question with a lookup and makes a second live edge for the same relation
impossible to insert. Restatement already depends on this being true; until
now nothing enforced it.
"""

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ag_catalog has to be on the path for the graphid casts below. A
    # migration that assumes the session already has it is how 0028 broke the
    # live upgrade: alembic opens its own connection and inherits nothing.
    #
    # Plain SET, not SET LOCAL, matching every other migration here. SET LOCAL
    # looks tidier because it expires with the transaction, but it is a no-op
    # that only warns when a statement runs outside one - so the tidier
    # spelling is the one that fails silently in the case this line exists to
    # prevent.
    op.execute('SET search_path = ag_catalog, "$user", public')

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.graph_node (
            node_id    bigint PRIMARY KEY,
            group_id   text   NOT NULL,
            name       text   NOT NULL,
            type       text   NOT NULL,
            aliases    text[] NOT NULL DEFAULT '{}',
            extra      jsonb  NOT NULL DEFAULT '{}'
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.graph_edge (
            edge_id            bigint PRIMARY KEY,
            group_id           text   NOT NULL,
            start_id           bigint NOT NULL,
            end_id             bigint NOT NULL,
            relation_type      text   NOT NULL,
            fact               text   NOT NULL,
            confidence         text   NOT NULL,
            causal_hint        text,
            causal_hint_origin text,
            t_valid            bigint NOT NULL,
            t_invalid          bigint,
            project            text,
            agent_id           text,
            provenance         jsonb  NOT NULL DEFAULT '{}',
            extra              jsonb  NOT NULL DEFAULT '{}'
        )
        """
    )

    # Note the shape of the jsonb reads below: `->>` straight to `::jsonb`,
    # with no `::text` in between. An agtype map or array refuses `::text`
    # with "agtype argument must resolve to a scalar value", so the obvious
    # `-> key ::text ::jsonb` fails at runtime on exactly the two properties
    # that are not scalars - `aliases` and `provenance`. `resolution.py` and
    # `erasure.py` both already use the working form.
    #
    # Backfill. `properties ->> '"key"'::agtype` is how every existing reader
    # gets at a property, and it returns real text rather than the
    # JSON-encoded form the Cypher path produces - which is the whole reason
    # `infra/db.agtype_str` exists and has drifted into four copies. Reading
    # through SQL here means no decoder is involved and no quotes to lose.
    op.execute(
        """
        INSERT INTO public.graph_node (node_id, group_id, name, type, aliases, extra)
        SELECT n.id::text::bigint,
               n.properties ->> '"group_id"'::agtype,
               n.properties ->> '"name"'::agtype,
               COALESCE(n.properties ->> '"type"'::agtype, 'thing'),
               COALESCE(
                   (SELECT array_agg(a)
                      FROM jsonb_array_elements_text(
                          COALESCE(
                              (n.properties ->> '"aliases"'::agtype)::jsonb,
                              '[]'::jsonb
                          )
                      ) AS a),
                   '{}'
               ),
               '{}'::jsonb
          FROM echo_memory."Node" n
        ON CONFLICT (node_id) DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO public.graph_edge (
            edge_id, group_id, start_id, end_id, relation_type, fact,
            confidence, causal_hint, causal_hint_origin, t_valid, t_invalid,
            project, agent_id, provenance, extra
        )
        SELECT e.id::text::bigint,
               e.properties ->> '"group_id"'::agtype,
               e.start_id::text::bigint,
               e.end_id::text::bigint,
               COALESCE(e.properties ->> '"relation_type"'::agtype, 'relates_to'),
               COALESCE(e.properties ->> '"fact"'::agtype, ''),
               COALESCE(e.properties ->> '"confidence"'::agtype, 'extracted'),
               e.properties ->> '"causal_hint"'::agtype,
               e.properties ->> '"causal_hint_origin"'::agtype,
               COALESCE((e.properties ->> '"t_valid"'::agtype)::bigint, 0),
               (e.properties ->> '"t_invalid"'::agtype)::bigint,
               e.properties ->> '"project"'::agtype,
               e.properties ->> '"agent_id"'::agtype,
               COALESCE(
                   (e.properties ->> '"provenance"'::agtype)::jsonb,
                   '{}'::jsonb
               ),
               '{}'::jsonb
          FROM echo_memory."FACT" e
        ON CONFLICT (edge_id) DO NOTHING
        """
    )

    # Incidence, both ways. Every read that walks reaches an edge from either
    # endpoint - `start_id = ANY(...) OR end_id = ANY(...)` appears in about a
    # dozen statements - so one index per direction, each scoped, because
    # every traversal is inside one group.
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_start_idx "
        "ON public.graph_edge (group_id, start_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_end_idx "
        "ON public.graph_edge (group_id, end_id)"
    )
    # The live subset is what almost every read wants, and a partial index
    # over it stays small as retired facts accumulate - which they do, because
    # supersession never deletes.
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_live_idx "
        "ON public.graph_edge (group_id, t_valid DESC) WHERE t_invalid IS NULL"
    )
    # The hot-path question `_find_active_edge` asks, answered as a lookup and
    # enforced as an invariant in the same object.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS graph_edge_active_uniq "
        "ON public.graph_edge (group_id, start_id, end_id, relation_type) "
        "WHERE t_invalid IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_hint_idx "
        "ON public.graph_edge (group_id, causal_hint) "
        "WHERE causal_hint IS NOT NULL AND t_invalid IS NULL"
    )
    # `reattribute.py` matches on this nested key, and it is the only part of
    # the provenance map anything looks up rather than carries.
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_session_idx "
        "ON public.graph_edge ((provenance ->> 'session_id'))"
    )
    # Full text moves with the text. BM25 reads this column directly, so the
    # GIN index has to live beside it rather than on AGE's copy.
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_edge_fact_fts_idx "
        "ON public.graph_edge USING gin (to_tsvector('english', fact))"
    )

    # One node per name per scope, case-insensitively. Migration 0016 made
    # this true in AGE; it has to stay true here or resolution starts creating
    # duplicates that nothing merges.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS graph_node_name_uniq "
        "ON public.graph_node (group_id, lower(name))"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS graph_node_aliases_idx "
        "ON public.graph_node USING gin (aliases)"
    )

    # New rows continue the existing numbering rather than restarting it. A
    # sequence that began at 1 would hand out ids that backfilled rows already
    # hold, and the primary key would reject the insert - at write time, in
    # production, not here.
    op.execute(
        """
        DO $$
        DECLARE next_node bigint; next_edge bigint;
        BEGIN
            SELECT COALESCE(max(node_id), 0) + 1 INTO next_node FROM public.graph_node;
            SELECT COALESCE(max(edge_id), 0) + 1 INTO next_edge FROM public.graph_edge;
            EXECUTE format(
                'CREATE SEQUENCE IF NOT EXISTS public.graph_node_id_seq START %s', next_node);
            EXECUTE format(
                'CREATE SEQUENCE IF NOT EXISTS public.graph_edge_id_seq START %s', next_edge);
            PERFORM setval('public.graph_node_id_seq', next_node, false);
            PERFORM setval('public.graph_edge_id_seq', next_edge, false);
        END $$
        """
    )


def downgrade() -> None:
    op.execute("DROP SEQUENCE IF EXISTS public.graph_edge_id_seq")
    op.execute("DROP SEQUENCE IF EXISTS public.graph_node_id_seq")
    op.execute("DROP TABLE IF EXISTS public.graph_edge")
    op.execute("DROP TABLE IF EXISTS public.graph_node")
