"""API models of the access API: catalog, effective access, grants, user directory."""

import datetime
from enum import StrEnum
from typing import Dict, List, Optional
import uuid

from pydantic import ConfigDict, Field

from medlogserver.model._base_model import MedLogBaseApiModel
from medlogserver.model.api_token_scope import TokenPreset
from medlogserver.model.user import User


# Raised through `access/errors.py`. Defined in the model layer, so that the response model and
# with it the API description can name every reason.
class DenialReason(StrEnum):
    """Why an action was refused or is not offered (`not_revocable_reason`), machine readable."""

    MISSING_CAPABILITY = "missing_capability"
    STUDY_DEACTIVATED = "study_deactivated"
    OWNERSHIP = "ownership"
    WINDOW_EXPIRED = "window_expired"
    HAS_INTAKES = "has_intakes"
    MANAGED_BY_IDP = "managed_by_idp"
    MANAGED_BY_CONFIG = "managed_by_config"
    SELF_ACTION = "self_action"
    LAST_ADMIN = "last_admin"
    PRIVILEGED_TARGET = "privileged_target"
    TOKEN_SCOPE = "token_scope"
    # Only a `not_revocable_reason`, never a refusal: the rows of an open study stand for every
    # logged in user and are not stored, so the way to take them back is closing the study.
    OPEN_ACCESS = "open_access"


# Mirrors `AccessDenied.to_body()` in `access/errors.py`, which renders the body.
class AccessDeniedResponse(MedLogBaseApiModel):
    """Body of a refusal by the access rules: 403, or 409 where the refusal depends on the
    state of the data (`has_intakes`, `last_admin`, `managed_by_idp`, `managed_by_config`).
    Fields that do not apply to a refusal are left out."""

    detail: str = Field(
        description="German, user facing: what is missing and who can do it instead."
    )
    reason: DenialReason
    missing_capability: Optional[str] = Field(
        default=None,
        description="The capability the caller (or the API token) lacks.",
        examples=["export.run"],
    )
    roles_providing_it: Optional[List[str]] = Field(
        default=None,
        description="German labels of the roles that provide the missing capability, or "
        "that may still do the refused action.",
        examples=[["Datenexport", "Studienleitung", "Administration"]],
    )
    study_deactivated: Optional[bool] = Field(
        default=None, description="`true` when the study is deactivated."
    )
    window_ends_at: Optional[datetime.datetime] = Field(
        default=None,
        description="With `window_expired`: when the window for deleting own data ended (UTC).",
    )
    token_preset: Optional[TokenPreset] = Field(
        default=None,
        description="With `token_scope`: the preset of the API token that limits the request.",
    )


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
    not_revocable_reason: Optional[DenialReason] = Field(
        default=None,
        description="Why not: `managed_by_idp`, `managed_by_config`, `missing_capability` or "
        "`token_scope`.",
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
    not_revocable_reason: Optional[DenialReason] = Field(
        default=None,
        description="Why not: `managed_by_idp`, `managed_by_config`, `missing_capability`, "
        "`token_scope`, or `open_access` for the rows of an open study (closing the study "
        "(`no_permissions` false; needs the capability `study.open_access`) takes them back).",
    )
