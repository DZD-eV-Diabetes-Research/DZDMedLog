"""Index the referencing side of the foreign keys to drug_attr_field_lov_item.

`drug_attr_ref_val` and `drug_attr_multi_ref_val` reference
`drug_attr_field_lov_item` with a composite foreign key
(field_name, value, importer_name, drug_dataset_version_fk), but had no index on
these columns: their primary keys start with `drug_id`. PostgreSQL does not
index referencing columns on its own, so deleting a single LOV item ran one full
scan of each table for the referential integrity check. With 6.9M and 1.5M rows
that was about 0.6 s per LOV item, more than 5 hours for the roughly 30k LOV
items of one MMI release. With these indexes the same delete takes a few seconds
(see issue #411). The obsolete drug cleanup of issue #331 indexed other foreign
keys (drug_code.drug_id, intake.drug_id, drug.source_dataset_id) and never
deleted LOV items, so it did not hit this.

The dataset version column comes first: the foreign key check can use the index
in any column order (all four are equality lookups), and the leading version
column also serves deletes and lookups scoped to one dataset version.

Plain CREATE INDEX, not CONCURRENTLY: migrations run in one transaction before
the server starts, and an interrupted CONCURRENTLY build would leave an invalid
index behind. Writes to the two tables wait while the indexes are built (about
12 s for the row counts above on a local PostgreSQL 16), reads do not.

Instances recovered by hand may already carry an index with exactly these
columns under another name. On PostgreSQL the migration renames such an index
instead of building a duplicate.

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
Create Date: 2026-11-30 00:00:00.000000

"""

from typing import Dict, List, Optional, Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e7f8a9b0c1d2"
down_revision: Union[str, Sequence[str], None] = "d6e7f8a9b0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# same names and column order as the Index entries in model/drug_data/drug_attr.py
LOV_ITEM_FK_INDEX_COLUMNS = [
    "drug_dataset_version_fk",
    "field_name",
    "value",
    "importer_name",
]
# (index name, table)
LOV_ITEM_FK_INDEXES = [
    ("ix_drug_attr_ref_val_lov_item_fk", "drug_attr_ref_val"),
    ("ix_drug_attr_multi_ref_val_lov_item_fk", "drug_attr_multi_ref_val"),
]


def _indexes(table: str) -> List[Dict]:
    return sa.inspect(op.get_bind()).get_indexes(table)


def _pg_index_is_valid(index_name: str) -> bool:
    """False for an index left behind by an interrupted CREATE INDEX CONCURRENTLY."""
    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT ix.indisvalid FROM pg_index ix "
                "JOIN pg_class c ON c.oid = ix.indexrelid "
                "WHERE c.relname = :name AND pg_catalog.pg_table_is_visible(c.oid)"
            ),
            {"name": index_name},
        )
        .scalar()
    )


def _adoptable_pg_index(table: str) -> Optional[str]:
    """Name of a valid, plain, non-unique index with exactly our columns, if any."""
    for index in _indexes(table):
        if index["unique"] or list(index["column_names"]) != LOV_ITEM_FK_INDEX_COLUMNS:
            continue
        dialect_options = index.get("dialect_options", {})
        if dialect_options.get("postgresql_where") is not None:
            continue  # a partial index does not cover every row
        if index.get("include_columns"):
            continue
        if not _pg_index_is_valid(index["name"]):
            continue
        return index["name"]
    return None


def upgrade():
    dialect = op.get_bind().dialect.name
    if dialect not in ("postgresql", "sqlite"):
        raise NotImplementedError(
            f"DZDMedLog only supports Postgres (and SQlite for local development). Please use another database as '{dialect}'"
        )

    for index_name, table in LOV_ITEM_FK_INDEXES:
        existing = {index["name"]: index for index in _indexes(table)}
        if index_name in existing:
            # Databases built from the current models (create_all) already have it.
            # On PostgreSQL an invalid leftover of that name is rebuilt.
            if dialect != "postgresql" or _pg_index_is_valid(index_name):
                continue
            op.drop_index(index_name, table_name=table)

        if dialect == "postgresql":
            adoptable = _adoptable_pg_index(table)
            if adoptable is not None:
                op.execute(f'ALTER INDEX "{adoptable}" RENAME TO "{index_name}"')
                continue

        op.create_index(index_name, table, LOV_ITEM_FK_INDEX_COLUMNS, unique=False)


def downgrade():
    for index_name, table in reversed(LOV_ITEM_FK_INDEXES):
        if index_name not in {index["name"] for index in _indexes(table)}:
            continue
        op.drop_index(index_name, table_name=table)
