"""the schema AGE leaves behind when you drop it

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-11

0046 ran `DROP EXTENSION age CASCADE` and said the graph had stopped being an
extension. `ag_catalog` is still there, empty, on every database that ever had
AGE - including the author's live store, checked after the upgrade:

    SELECT nspname FROM pg_namespace WHERE nspname LIKE 'ag%';
     ag_catalog

    objects in it: 0 relations, 0 functions, 0 types

The reason is that AGE's install script runs `CREATE SCHEMA ag_catalog`
itself rather than declaring the schema as the extension's own, so the schema
is not an extension member and `DROP EXTENSION` does not take it.

That is cosmetic on its own. It stops being cosmetic beside `baseline.sql`,
which installs a fresh database without ever creating that schema: the two
install paths would then produce databases that differ, and
`test_the_two_install_paths_agree` would be right to fail. One of the two had
to move, and the one to move is the leftover.

## Only when it is empty

`DROP SCHEMA ag_catalog CASCADE` would be the short way to write this and the
wrong one. If anything is in there - a store that reinstalled AGE for its own
reasons, a half-finished drop - CASCADE destroys it silently, and this
migration's whole claim is that it removes nothing anybody is using. So the
DO block checks for relations, functions AND types first and leaves the schema
alone if it finds any, which turns the dangerous case into a no-op rather than
into a loss.

An empty `IF EXISTS` drop is also correct on a database that never had AGE,
which is every database installed from the baseline.
"""

from __future__ import annotations

from alembic import op

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_namespace WHERE nspname = 'ag_catalog'
            ) AND NOT EXISTS (
                SELECT 1
                  FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = 'ag_catalog'
                UNION ALL
                SELECT 1
                  FROM pg_proc p
                  JOIN pg_namespace n ON n.oid = p.pronamespace
                 WHERE n.nspname = 'ag_catalog'
                UNION ALL
                SELECT 1
                  FROM pg_type t
                  JOIN pg_namespace n ON n.oid = t.typnamespace
                 WHERE n.nspname = 'ag_catalog'
            ) THEN
                EXECUTE 'DROP SCHEMA ag_catalog';
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    # Recreated empty, which is exactly what it was. Nothing was in it to
    # restore, and recreating it is what lets 0046's downgrade reinstall the
    # extension into the schema name it expects.
    op.execute("CREATE SCHEMA IF NOT EXISTS ag_catalog")
