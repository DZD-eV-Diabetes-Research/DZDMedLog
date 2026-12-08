"""Add search_substance_content to drug_search_generic_sql_cache

Drugs can be found by their active substances (GitHub issue #421). Importers
declare which fields hold them, and the search index keeps their display texts
in this column of their own, so substance hits can be ranked after all hits
through the name, codes or other searchable fields.

The column is filled by the index build, not by the drug import. NULL means "no
substance data", which is what every row holds until the next drug release
import. That import rebuilds the index anyway, so this migration forces no
rebuild and the search stays available during and after the upgrade. Until then
the search behaves exactly as before.

A plain ADD COLUMN on both databases: a nullable column without default is a
catalog-only change on PostgreSQL and a native ALTER TABLE on SQLite.
`batch_alter_table` would copy the whole cache table on SQLite.

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-12-08 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f8a9b0c1d2e3"
down_revision: Union[str, Sequence[str], None] = "e7f8a9b0c1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "drug_search_generic_sql_cache"
COLUMN = "search_substance_content"


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns(TABLE)
    return COLUMN in {column["name"] for column in columns}


def upgrade():
    if _has_column():
        # databases built from the current models (create_all) already have it
        return
    op.add_column(TABLE, sa.Column(COLUMN, sa.String(), nullable=True))


def downgrade():
    if not _has_column():
        return
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(TABLE) as batch_op:
            batch_op.drop_column(COLUMN)
    else:
        op.drop_column(TABLE, COLUMN)
