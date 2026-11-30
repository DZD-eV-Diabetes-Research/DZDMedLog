from typing import List, Self, Optional, Literal
import uuid
import datetime
from sqlmodel import Field, SQLModel, select, desc
from sqlalchemy import String, Integer, Column, SmallInteger
from sqlalchemy.sql.operators import is_

from medlogserver.model.drug_data._base import (
    DrugModelTableBase,
)


class DrugDataSetVersion(DrugModelTableBase, table=True):
    __tablename__ = "drug_dataset_version"
    __table_args__ = {
        "comment": "Tracks different version of same drug indexes that were imported"
    }
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    dataset_version: str = Field(
        description="Must be sortable to determine which dataset is the latest",
    )
    dataset_source_name: str = Field(
        description="If a drugdataset has multiple versions the 'dataset_name' is the key to group them."
    )

    dataset_link: Optional[str] = Field(
        description="If the dataset has some kind of Website or source info page, paste it here"
    )
    is_custom_drugs_collection: bool = Field(
        default=False,
        description="Every drug dataset source has a 'special' version that will group custom drugs",
    )
    current_active: Optional[bool] = Field(
        description="States if this dataset used in the backend or just archived. Only one dataset is allowed to be active."
    )
    import_path: Optional[str] = Field(
        default=None,
        description="The source file or directory for the drug data import.",
    )
    import_status: Literal["init", "queued", "running", "failed", "done"] = Field(
        default="queued",
        description="Is the data for this drug data set allready imported or queued for importing.",
        sa_column=Column(
            String
        ),  # , sa_column=Column(String) -> https://github.com/fastapi/sqlmodel/issues/57 + https://github.com/fastapi/sqlmodel/issues/67
    )
    import_error: Optional[str] = Field(
        default=None,
        description="If the drug data import failes, the error stacktrace will be logged here.",
    )
    import_start_datetime_utc: Optional[datetime.datetime] = Field(
        description="Datetime when the imported for this drug dataset was started"
    )

    import_end_datetime_utc: Optional[datetime.datetime] = Field(
        default=None,
        description="Datetime when the imported for this drug dataset was started",
    )
    activated_date_datetime_utc: Optional[datetime.datetime] = Field(
        default=None,
        description="Datetime when the dataset was set to `current_active`=`True`",
    )
    disabled_date_datetime_utc: Optional[datetime.datetime] = Field(
        default=None,
        description="Datetime when the dataset was set from `current_active`=`True` to `current_active`=`False`",
    )
    cleaned_date_datetime_utc: Optional[datetime.datetime] = Field(
        default=None,
        description="Datetime when the dataset was cleaned of unused drug data after being disabled.",
    )


# The one definition of "the active drug dataset". Everything that decides which
# drugs users see (the drug list, the search index, the reference value lists, the
# export schema, the health report) has to agree on it, so it lives here, where the
# db layer and the importers can both import it.


def current_active_dataset_version_conditions(dataset_source_name: str) -> list:
    """WHERE conditions matching the finished and activated (non custom) dataset version.

    A queued, running or failed version never matches, so an import that is in
    progress, was interrupted or failed can not replace the previous complete dataset
    (issue #411). Do not select the active version by sorting on `current_active`
    instead: versions that were never activated have `current_active` NULL, and
    PostgreSQL sorts NULL first in descending order.
    """
    return [
        DrugDataSetVersion.dataset_source_name == dataset_source_name,
        is_(DrugDataSetVersion.is_custom_drugs_collection, False),
        is_(DrugDataSetVersion.current_active, True),
        DrugDataSetVersion.import_status == "done",
    ]


def select_current_active_dataset_version(dataset_source_name: str):
    """Query for the active dataset version of a source. Yields no row before the
    first import of that source has finished."""
    return (
        select(DrugDataSetVersion)
        .where(*current_active_dataset_version_conditions(dataset_source_name))
        # Activation deactivates every other version, so there is at most one row.
        # The order only makes the result deterministic should that ever break.
        .order_by(desc(DrugDataSetVersion.dataset_version))
        .limit(1)
    )


def current_active_dataset_version_id_subquery(dataset_source_name: str):
    """Scalar subquery for the id of the active dataset version (NULL if there is none)."""
    return (
        select(DrugDataSetVersion.id)
        .where(*current_active_dataset_version_conditions(dataset_source_name))
        .order_by(desc(DrugDataSetVersion.dataset_version))
        .limit(1)
        .scalar_subquery()
    )
