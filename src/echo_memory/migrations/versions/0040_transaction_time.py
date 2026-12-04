"""a fact now records when it was learned, not only when it was true

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-04

A fact has carried two instants since 0001: `t_valid` and `t_invalid`, the
window in which the world matched it. `as_of` reads that window, which is how
this store answers "what was believed in March".

Except it does not answer that. It answers "what was TRUE in March", and the
two differ exactly when they matter most:

    the price changed on 1 March and we were told on 4 December
    the fact was wrong from the day it was written and we found out today

Valid time alone cannot express either. Correcting a mistake and recording a
change of the world produce the identical pair of timestamps, so an audit
that asks "when did this store start believing the wrong thing" has nothing
to read. That is the question a compliance review asks, and this project
already ships an erasure path and a compliance posture that invite it.

So every fact gains `t_created` and `t_expired`: when this store began
asserting it, and when it stopped. Four fields, which is what a bitemporal
record actually is and what Zep's Graphiti has carried while this project has
been claiming bitemporality on two.

## The backfill is exact, not a guess

Every fact written before this migration had `t_valid` set to `int(time.time())`
at the moment of the write, by `write_episode`, with no way for a caller to
pass anything else. `_invalidate_edge` did the same for `t_invalid`. So for
all existing data, transaction time and valid time ARE the same instant, and
copying one onto the other is a statement of what happened rather than an
approximation of it.

That stops being true for facts written after this, which is the point.

## Why the properties and not columns

`t_valid` and `t_invalid` live inside the edge's agtype `properties`, and the
read path, the audit trail, the bundle exporter and the eval harness all
address them there. Putting their transaction-time counterparts somewhere
else would mean two representations of one concept, and the first query
written against the wrong one would be correct-looking and wrong.
"""

from alembic import op

from echo_memory.infra.db import GRAPH_NAME as GRAPH

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # search_path per migration, set here rather than inherited. A migration
    # that touches graphid without setting it has shipped twice in this
    # project and blocked a live upgrade both times.
    op.execute("LOAD 'age'")
    op.execute('SET search_path = ag_catalog, "$user", public')

    # SET on a property that does not exist creates it, so this is one pass
    # over the FACT edges rather than a read and a conditional write.
    op.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH ()-[e:FACT]->()
            SET e.t_created = e.t_valid, e.t_expired = e.t_invalid
        $$) AS (r agtype)"""
    )
    # Indexed for the same reason 0001's bitemporal predicate eventually was:
    # a read that filters on these has to find them without walking the
    # scope. Expression indexes over the agtype properties, matching the
    # shape the read path uses.
    #
    # The key is an agtype literal, quotes included: `properties ->> 'x'`
    # fails with "Expected agtype value" because the operator takes agtype on
    # both sides. Cast to bigint so the index answers a range predicate
    # rather than a text one.
    for field in ("t_created", "t_expired"):
        op.execute(
            f'''
            CREATE INDEX IF NOT EXISTS fact_{field}_idx
                ON {GRAPH}."FACT" (
                    (properties ->> '"group_id"'::agtype),
                    ((properties ->> '"{field}"'::agtype)::bigint)
                )
            '''
        )


def downgrade() -> None:
    op.execute("LOAD 'age'")
    op.execute('SET search_path = ag_catalog, "$user", public')
    for field in ("t_created", "t_expired"):
        op.execute(f"DROP INDEX IF EXISTS {GRAPH}.fact_{field}_idx")
    op.execute(
        f"""SELECT * FROM cypher('{GRAPH}', $$
            MATCH ()-[e:FACT]->()
            REMOVE e.t_created
            REMOVE e.t_expired
        $$) AS (r agtype)"""
    )
