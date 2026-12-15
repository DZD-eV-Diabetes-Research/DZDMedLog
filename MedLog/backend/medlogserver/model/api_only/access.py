"""API models of the access API: catalog, effective access, grants, user directory."""

import datetime
from typing import Dict, List, Optional
import uuid

from pydantic import ConfigDict, Field

from medlogserver.model._base_model import MedLogBaseApiModel
from medlogserver.model.user import User


class CapabilityRead(MedLogBaseApiModel):
    key: str = Field(examples=["export.run"])
    scope: str = Field(description="`study` or `instance`.", examples=["study"])
    blocked_when_study_deactivated: bool = Field(
        description="Granted, but not effective while the study is deactivated."
    )
    label: str = Field(description="German, user facing.", examples=["Daten exportieren"])
    description: str = Field(description="German, user facing.")
    roles_providing_it: List[str] = Field(
        description="German labels of the roles that provide this capability."
    )


class RoleRead(MedLogBaseApiModel):
    key: str = Field(examples=["exporter"])
    label: str = Field(description="German, user facing.", examples=["Datenexport"])
    description: str = Field(description="German, user facing.")
    allowed_scopes: List[str] = Field(examples=[["study", "all_studies"]])
    capabilities: List[str] = Field(
        description="Every capability of the role. Study capabilities of an instance role "
        "apply to every study."
    )
    grantable_by_me: Dict[str, bool] = Field(
        description="Per allowed scope: whether the caller may grant this role in that scope "
        "(for scope `study`: on at least one study).",
        examples=[{"study": True, "all_studies": False}],
    )


class AccessCatalogRead(MedLogBaseApiModel):
    capabilities: List[CapabilityRead]
    roles: List[RoleRead]


class RoleAssignmentRead(MedLogBaseApiModel):
    role: str = Field(examples=["interviewer"])
    scope: str = Field(examples=["study"])
    source: str = Field(
        description="`manual`, `oidc:<provider>`, `config`, `provisioning`, `legacy` or "
        "`open_access` (every logged in user on an open study, never stored).",
        examples=["manual"],
    )
    grant_id: Optional[uuid.UUID] = Field(
        default=None, description="`null` for rights that are not stored as a grant."
    )
    expires_at: Optional[datetime.datetime] = None
    study_id: Optional[uuid.UUID] = None


class GlobalAccessRead(MedLogBaseApiModel):
    roles: List[RoleAssignmentRead]
    capabilities: List[str]


class StudyAccessRead(MedLogBaseApiModel):
    study_id: uuid.UUID
    deactivated: bool
    no_permissions: bool = Field(description="The study is open to every logged in user.")
    capabilities: List[str]
    suppressed_by_deactivation: List[str] = Field(
        description="Granted, but not effective because the study is deactivated."
    )
    roles: List[RoleAssignmentRead] = Field(
        description="Every role that gives access to this study: study, all studies, "
        "instance and open access."
    )


class MyAccessRead(MedLogBaseApiModel):
    user_id: uuid.UUID
    mode: str = Field(
        description="How rights are managed: `ui` (in MedLog), `mixed` (identity provider "
        "and MedLog) or `idp` (identity provider; manual grants only as emergency grants "
        "by an administrator).",
        examples=["ui"],
    )
    instance: GlobalAccessRead
    all_studies: GlobalAccessRead = Field(
        description="Study capabilities that apply to every study, including later ones."
    )
    studies: Dict[uuid.UUID, StudyAccessRead] = Field(
        description="Every study the caller can see (`study.view`)."
    )
    can_use_user_directory: bool


class UserDirectoryEntry(MedLogBaseApiModel):
    """An account as the user directory shows it: no e-mail, no rights."""

    id: uuid.UUID
    user_name: str
    display_name: Optional[str] = None
    deactivated: bool

    @classmethod
    def from_user(cls, user: User) -> "UserDirectoryEntry":
        return cls(
            id=user.id,
            user_name=user.user_name,
            display_name=user.display_name,
            deactivated=user.deactivated,
        )


class AccessGrantCreate(MedLogBaseApiModel):
    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    role: str = Field(examples=["exporter"])
    scope: str = Field(description="`study`, `all_studies` or `instance`.", examples=["study"])
    study_id: Optional[uuid.UUID] = Field(
        default=None, description="Set exactly when the scope is `study`."
    )
    expires_at: Optional[datetime.datetime] = Field(
        default=None,
        description="Optional end of the grant (UTC). Required for an emergency grant when "
        "the identity provider manages rights.",
    )
    reason: Optional[str] = Field(
        default=None,
        max_length=1024,
        description="Why the grant is given. Required for an emergency grant.",
    )


class AccessGrantRead(MedLogBaseApiModel):
    id: uuid.UUID
    user_id: uuid.UUID
    user: UserDirectoryEntry
    role: str
    role_label: str
    scope: str
    study_id: Optional[uuid.UUID] = None
    study_name: Optional[str] = None
    source: str
    expires_at: Optional[datetime.datetime] = None
    is_expired: bool
    granted_by_user_id: Optional[uuid.UUID] = None
    granted_at: datetime.datetime
    reason: Optional[str] = None
    revocable_by_me: bool = Field(
        description="Whether the caller may revoke this grant. The last active administrator "
        "is checked only when revoking."
    )
    not_revocable_reason: Optional[str] = Field(
        default=None,
        description="Why not: `managed_by_idp`, `managed_by_config` or `missing_capability`.",
    )


class StudyAccessEntryRead(MedLogBaseApiModel):
    """One row of the access list of a study: who has access, through which role and source."""

    user: Optional[UserDirectoryEntry] = Field(
        description="`null` for the rows of an open study: every logged in user."
    )
    holder_label: str = Field(
        description="German, user facing: the display name of the user, or "
        '"Alle angemeldeten Benutzer (offene Studie)".'
    )
    role: str
    role_label: str
    scope: str
    source: str
    grant_id: Optional[uuid.UUID] = None
    expires_at: Optional[datetime.datetime] = None
    revocable_by_me: bool
    not_revocable_reason: Optional[str] = None
