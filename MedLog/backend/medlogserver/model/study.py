from typing import AsyncGenerator, List, Optional, Literal, Sequence, Annotated, Dict
from pydantic import validate_email, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError
from fastapi import Depends
import contextlib
import enum
from typing import Optional
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import Field, select, delete, Column, JSON, SQLModel
import datetime
import re
import unicodedata
import uuid
from uuid import UUID


from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model._base_model import (
    MedLogBaseModel,
    BaseTable,
    ExportBaseModel,
    TimestampModel,
)


log = get_logger()
config = Config()


class ProbandExternalIdNormalization(str, enum.Enum):
    """How a proband external ID is normalized before it is validated, stored and matched.

    Applied per study. Replaces the former global ``PROBAND_IDS_CASE_SENSETIVE`` flag.
    """

    NONE = "none"  # store/match exactly as entered (case-sensitive)
    UPPERCASE = "uppercase"  # fold to upper case (e.g. "aaa1111" -> "AAA1111")
    LOWERCASE = "lowercase"  # fold to lower case (e.g. "AAA1111" -> "aaa1111")


def normalize_proband_external_id(
    value: Optional[str],
    normalization: Optional["ProbandExternalIdNormalization"],
) -> Optional[str]:
    """Apply a study's proband-ID normalization rule to a raw value.

    Pure/side-effect free so it can be shared between the write path, the lookup
    path and the validation endpoint (single source of truth). ``None`` in -> ``None`` out.

    Leading/trailing whitespace is *always* stripped, independent of the case rule
    (including ``NONE``). This happens before validation, storage and matching so that a
    value like ``"AAA1111 "`` can never be stored-with-space and then silently fail to
    match later exact-value lookups.
    """
    if value is None:
        return None
    value = value.strip()
    if normalization == ProbandExternalIdNormalization.UPPERCASE:
        return value.upper()
    if normalization == ProbandExternalIdNormalization.LOWERCASE:
        return value.lower()
    return value


# A study name as accepted from API clients: surrounding whitespace is stripped and an
# empty (or whitespace-only) name is rejected (issue #177). The DB column itself stays
# nullable, so studies stored without a name before this rule existed can still be loaded.
StudyDisplayName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]


STUDY_KEY_MAX_LENGTH = 64
STUDY_KEY_FALLBACK = "study"

# A study key as accepted from API clients: lower case letters, digits and single hyphens
# between them. Not normalized: a key is referenced by configuration, so the client sees
# exactly what is stored.
STUDY_KEY_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
StudyKey = Annotated[
    str,
    StringConstraints(pattern=STUDY_KEY_PATTERN, min_length=1, max_length=STUDY_KEY_MAX_LENGTH),
]


def study_key_is_valid(value: str) -> bool:
    return len(value) <= STUDY_KEY_MAX_LENGTH and re.fullmatch(STUDY_KEY_PATTERN, value) is not None

STUDY_KEY_DESCRIPTION = (
    "Stable technical identifier of the study, referenced by configuration such as the "
    "OpenID Connect study mapping. Lower case letters, digits and single hyphens, at most "
    f"{STUDY_KEY_MAX_LENGTH} characters. Unlike the name it does not change on rename."
)


class StudyBase(MedLogBaseModel, table=False):
    display_name: Optional[str] = Field(
        default=None,
        index=True,
        max_length=128,
        unique=True,
        schema_extra={
            "examples": [
                "Prädiabetes-Lebensstil-Interventions-Studie (PLIS)",
                "BARIA-DDZ-Studie",
            ]
        },
    )
    no_permissions: bool = Field(
        default=config.APP_STUDY_PERMISSION_SYSTEM_DISABLED_BY_DEFAULT,
        description="If this is set to True all user have access as interviewers to the study. This can be utile when this MedLog instance only host one study. Admin access still need to be allocated explicit.",
    )
    proband_external_id_pattern: Optional[str] = Field(
        default=None,
        max_length=1024,
        description=(
            "Optional regular expression a proband external ID must fully match to be accepted "
            "for this study. If unset (default), any proband ID is accepted (status quo). "
            "The pattern is validated (compiled) when the study is saved."
        ),
        schema_extra={"examples": ["^[A-Z]{3}[0-9]{4}$"]},
    )
    proband_external_id_pattern_error_text: Optional[str] = Field(
        default=None,
        max_length=1024,
        description=(
            "Human-readable error text shown when a proband ID does not match "
            "'proband_external_id_pattern'. Should describe the expected format in plain "
            "language instead of exposing the raw regular expression. A generic fallback text "
            "is used when unset."
        ),
        schema_extra={"examples": ["Expected 3 uppercase letters followed by 4 digits, e.g. AAA1111"]},
    )
    proband_external_id_normalization: ProbandExternalIdNormalization = Field(
        default=ProbandExternalIdNormalization.NONE,
        description=(
            "How proband external IDs are normalized before validation, storage and matching "
            "for this study. Replaces the former global 'PROBAND_IDS_CASE_SENSETIVE' flag."
        ),
    )
    proband_external_id_example: Optional[str] = Field(
        default=None,
        max_length=1024,
        description=(
            "Optional positive example of a valid proband external ID for this study "
            "(e.g. 'AAA1111'), so the frontend can proactively show 'e.g. …' next to the "
            "input. Purely informational — it is not validated against the pattern."
        ),
        schema_extra={"examples": ["AAA1111"]},
    )


class StudyCreateAPI(StudyBase, table=False):
    display_name: StudyDisplayName = Field(
        description="Name of the study. Required and must be unique across all studies.",
        schema_extra={
            "examples": [
                "Prädiabetes-Lebensstil-Interventions-Studie (PLIS)",
                "BARIA-DDZ-Studie",
            ]
        },
    )
    key: Optional[StudyKey] = Field(
        default=None,
        description=f"{STUDY_KEY_DESCRIPTION} Omit to derive it from the name.",
        schema_extra={"examples": ["plis"]},
    )


class StudyCloneAPI(MedLogBaseModel, table=False):
    """Request body for cloning the setup of an existing study into a new one.

    Only the name is provided by the caller. Everything else that makes up the *setup*
    of the source study (all :class:`StudyCreateAPI` fields, e.g. the proband-ID pattern)
    plus its event structure is copied by the backend. See ``POST /study/{study_id}/clone``.
    """

    display_name: StudyDisplayName = Field(
        description=(
            "Name of the new study. Must be unique across all studies, like any study name."
        ),
        schema_extra={"examples": ["BARIA-DDZ-Studie (Follow-Up)"]},
    )
    key: Optional[StudyKey] = Field(
        default=None,
        description=(
            f"{STUDY_KEY_DESCRIPTION} Omit to derive it from the new name; the key of the "
            "source study is never copied."
        ),
        schema_extra={"examples": ["baria-ddz-follow-up"]},
    )


class StudyUpdate(StudyBase, table=False):
    display_name: Optional[StudyDisplayName] = Field(
        default=None,
        description="New name of the study. Omit to keep the current name; it can not be removed.",
    )
    deactivated: bool = Field(default=False)
    key: Optional[StudyKey] = Field(
        default=None,
        description=(
            f"{STUDY_KEY_DESCRIPTION} Omit to keep the current key. Changing it needs "
            "`access.grant_global` and the query parameter `confirm_key_change=true`, "
            "because configuration that references the old key stops matching."
        ),
    )

    @field_validator("display_name", "key")
    @classmethod
    def refuse_null(cls, value: Optional[str], info) -> str:
        # Only runs when the client sends the field, so a PATCH without it keeps the
        # current value. An explicit null would wipe it, which is not allowed (#177).
        if value is None:
            raise ValueError(f"A study must have a {info.field_name}")
        return value


class StudyCreate(StudyBase, table=False):
    deactivated: bool = Field(default=False)
    id: Optional[uuid.UUID] = Field(default_factory=uuid.uuid4)
    # None: derived from the display name on insert (see
    # `medlogserver.db.study_key.fill_missing_study_key`).
    key: Optional[StudyKey] = Field(default=None)

_STUDY_KEY_TRANSLITERATION = str.maketrans(
    {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "ae", "Ö": "oe", "Ü": "ue", "ß": "ss"}
)


def study_key_base(display_name: Optional[str]) -> str:
    """Derive the slug part of a study key from a display name.

    German umlauts are transliterated (ä -> ae), other accents are stripped, everything
    outside ``[a-z0-9]`` becomes a single ``-``. An empty result falls back to
    ``"study"``. The result leaves room for a numeric suffix (see
    ``unique_study_key``).
    """
    value = (display_name or "").translate(_STUDY_KEY_TRANSLITERATION)
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    # Keep room for a "-<n>" suffix when deduplicating.
    value = value[: STUDY_KEY_MAX_LENGTH - 8].strip("-")
    return value or STUDY_KEY_FALLBACK


def unique_study_key(base: str, taken: "set[str]") -> str:
    """Return ``base``, or ``base-2``, ``base-3``, ... whichever is not in ``taken``."""
    if base not in taken:
        return base
    number = 2
    while f"{base}-{number}" in taken:
        number += 1
    return f"{base}-{number}"


class Study(StudyCreate, BaseTable, TimestampModel, table=True):
    __tablename__ = "study"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4,
        primary_key=True,
        index=True,
        nullable=False,
        unique=True,
        # sa_column_kwargs={"server_default": text("gen_random_uuid()")},
    )
    # Stable, technical identifier of the study (slug), referenced by configuration such
    # as the OIDC study mapping. Unlike the display name it does not change on rename.
    # Filled automatically from the display name on insert when not set explicitly
    # (see `medlogserver.db.study_key.fill_missing_study_key`). Kept out of the export, so the
    # export format stays the same.
    key: Optional[str] = Field(
        default=None,
        max_length=STUDY_KEY_MAX_LENGTH,
        index=True,
        unique=True,
        nullable=False,
    )


class StudyApiRead(StudyCreate, BaseTable, TimestampModel, table=False):
    """Study as returned by the API: the stored study plus config-derived OIDC facts.

    ``Study`` is ``table=True``, so computed API-only fields can not be added to it.
    This read model mirrors the existing ``StudyExport`` pattern instead.
    """

    # `StudyCreate` declares `id` as `Optional[uuid.UUID]`; `Study` re-declares it as
    # required. A read model built on `StudyCreate` inherits the Optional version, so
    # without this override all four study endpoints would start advertising a nullable
    # `id` in the OpenAPI schema. Harmless at runtime, but a visible contract change for
    # any generated client, so keep `id` required.
    id: uuid.UUID
    key: str = Field(description=STUDY_KEY_DESCRIPTION)

    oidc_managed_permissions: List[str] = Field(
        default_factory=list,
        description=(
            "Study role keys (viewer, interviewer, exporter, study_admin) an OIDC group "
            "mapping (STUDY_PERMISSION_MAPPING, all providers) gives on this study. The sync "
            "adds and removes these grants at every login of a mapped user, so grants with an "
            "OIDC source can not be changed lastingly in MedLog. Empty when no mapping "
            "references the study."
        ),
    )
    is_oidc_permission_managed: bool = Field(
        default=False,
        description=(
            "Convenience flag: true when oidc_managed_permissions is not empty. Clients "
            "should hide the study's permission management and warn before renaming the "
            "study, because a mapping may still reference it by its display name (the old "
            "form, matched exactly) and no longer finds it after a rename."
        ),
    )

    @classmethod
    def from_study(cls, study: "Study") -> "StudyApiRead":
        managed_roles = config.get_oidc_managed_study_roles(study.key, study.display_name)
        return cls.model_validate(
            study,
            update={
                "oidc_managed_permissions": managed_roles,
                "is_oidc_permission_managed": bool(managed_roles),
            },
        )


class StudyExport(StudyCreate, BaseTable, table=False):
    deactivated: bool = Field(exclude=True)
    key: Optional[str] = Field(default=None, exclude=True)
    no_permissions: bool = Field(exclude=True)
    created_at: datetime.datetime = Field(exclude=True)
    # Proband ID input helpers for the UI, no study data (issue #389).
    # `proband_external_id_pattern` stays in the export.
    proband_external_id_example: Optional[str] = Field(default=None, exclude=True)
    proband_external_id_pattern_error_text: Optional[str] = Field(
        default=None, exclude=True
    )
    proband_external_id_normalization: ProbandExternalIdNormalization = Field(
        default=ProbandExternalIdNormalization.NONE, exclude=True
    )
