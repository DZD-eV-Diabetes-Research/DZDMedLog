"""API models of the access API: catalog, effective access, grants, user directory."""

import datetime
from typing import Dict, List, Optional
import uuid

from pydantic import Field

from medlogserver.model._base_model import MedLogBaseApiModel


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
