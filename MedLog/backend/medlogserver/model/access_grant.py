"""Grants and the access audit log.

A grant gives one role to one user, with a scope (`instance`, `study` or `all_studies`) and a
source (`manual`, `oidc:<provider-slug>`, `config`, `provisioning`, `legacy`). Sources never
overwrite each other: the same person may hold the same role from two sources.

The audit log is append only. Its user and study columns are plain UUIDs without foreign keys,
with the names copied into `details`, so it survives the deletion of users and studies.
"""

import datetime
from typing import Any, Dict, Optional
import uuid

from pydantic import BaseModel, ConfigDict
from sqlalchemy import CheckConstraint, Column, ForeignKey, Index, JSON, Uuid, text
from sqlmodel import Field

from medlogserver.model._base_model import (
    BaseTable,
    MedLogBaseModel,
    get_now_datetime_witout_timezone,
)

ACCESS_GRANT_SCOPES = ("instance", "study", "all_studies")


class AccessGrant(MedLogBaseModel, BaseTable, table=True):
    __tablename__ = "access_grant"
    __table_args__ = (
        CheckConstraint(
            "scope IN ('instance', 'study', 'all_studies')",
            name="ck_access_grant_scope",
        ),
        CheckConstraint(
            "(scope = 'study' AND study_id IS NOT NULL) OR (scope <> 'study' AND study_id IS NULL)",
            name="ck_access_grant_study_iff_study_scope",
        ),
        # Two partial unique indexes instead of one with coalesce(): works on SQLite and
        # Postgres alike.
        Index(
            "uq_access_grant_study_scoped",
            "user_id",
            "role",
            "study_id",
            "source",
            unique=True,
            sqlite_where=text("study_id IS NOT NULL"),
            postgresql_where=text("study_id IS NOT NULL"),
        ),
        Index(
            "uq_access_grant_unscoped",
            "user_id",
            "role",
            "scope",
            "source",
            unique=True,
            sqlite_where=text("study_id IS NULL"),
            postgresql_where=text("study_id IS NULL"),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True, nullable=False)
    user_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid(),
            ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    role: str = Field(max_length=64)
    scope: str = Field(max_length=16)
    study_id: Optional[uuid.UUID] = Field(
        default=None,
        sa_column=Column(
            Uuid(),
            ForeignKey("study.id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
    )
    source: str = Field(max_length=64)
    expires_at: Optional[datetime.datetime] = Field(default=None)
    # no foreign key: a grant stays valid when the person who granted it is deleted
    granted_by_user_id: Optional[uuid.UUID] = Field(default=None)
    granted_at: datetime.datetime = Field(
        default_factory=get_now_datetime_witout_timezone, nullable=False
    )
    reason: Optional[str] = Field(default=None, max_length=1024)


class AuditActorKind:
    USER = "user"
    OIDC_SYNC = "oidc_sync"
    CONFIG = "config"
    CLI = "cli"
    MIGRATION = "migration"
    SYSTEM = "system"


class AuditAction:
    """What an audit event records. Stored as a plain string."""

    GRANT_CREATED = "grant_created"
    GRANT_REVOKED = "grant_revoked"
    GRANT_EXPIRED = "grant_expired"
    USER_CREATED = "user_created"
    USER_DEACTIVATED = "user_deactivated"
    USER_REACTIVATED = "user_reactivated"
    # Profile fields (email, display name, email verified) changed by user management. The
    # details hold the old and new value of each changed field.
    USER_UPDATED = "user_updated"
    PASSWORD_SET = "password_set"
    # The password login of a local account, removed at its first OpenID Connect login (see
    # `access/first_oidc_login.py`).
    PASSWORD_REMOVED = "password_removed"
    TOKEN_CREATED = "token_created"
    TOKEN_REVOKED = "token_revoked"
    # Created through the API, as a clone, or from the OpenID Connect study mapping. Records
    # whether the study started open (`no_permissions`), which gives every user data access.
    STUDY_CREATED = "study_created"
    STUDY_KEY_CHANGED = "study_key_changed"
    STUDY_OPEN_ACCESS_CHANGED = "study_open_access_changed"
    STUDY_DEACTIVATED = "study_deactivated"
    STUDY_REACTIVATED = "study_reactivated"
    EXPORT_CREATED = "export_created"
    EXPORT_DOWNLOADED = "export_downloaded"
    # The grants of one OpenID Connect provider brought in line with the user's groups.
    OIDC_SYNC = "oidc_sync"
    # A grant of a provider that is no longer configured became `legacy`.
    GRANT_SOURCE_CHANGED = "grant_source_changed"
    # Written by the migration from the old rights (its revision keeps its own copy).
    MIGRATED = "migrated"
    MIGRATION_DROPPED = "migration_dropped"


class AccessAuditEvent(MedLogBaseModel, BaseTable, table=True):
    __tablename__ = "access_audit_event"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True, nullable=False)
    at: datetime.datetime = Field(
        default_factory=get_now_datetime_witout_timezone, nullable=False, index=True
    )
    actor_user_id: Optional[uuid.UUID] = Field(default=None)
    actor_token_id: Optional[uuid.UUID] = Field(default=None)
    actor_kind: str = Field(max_length=16)
    action: str = Field(max_length=64, index=True)
    target_user_id: Optional[uuid.UUID] = Field(default=None, index=True)
    study_id: Optional[uuid.UUID] = Field(default=None, index=True)
    role: Optional[str] = Field(default=None, max_length=64)
    scope: Optional[str] = Field(default=None, max_length=16)
    source: Optional[str] = Field(default=None, max_length=64)
    reason: Optional[str] = Field(default=None, max_length=1024)
    details: Optional[Dict[str, Any]] = Field(default=None, sa_column=Column(JSON))


class AccessGrantProvisioning(BaseModel):
    """One grant in a provisioning file (`APP_PROVISIONING_DATA_YAML_FILES`). It is stored with
    the source `provisioning`; role and scope are checked against the role registry when the
    file is loaded."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    role: str
    scope: str
    study_id: Optional[uuid.UUID] = None
