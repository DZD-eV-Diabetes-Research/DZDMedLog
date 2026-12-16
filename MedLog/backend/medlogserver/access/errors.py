"""Uniform, explainable access errors.

Every refusal carries a machine readable `reason` next to the German, user facing `detail`, so
the client can explain why something is not possible and who can do it instead:

    {"detail": "...", "reason": "missing_capability", "missing_capability": "export.run",
     "roles_providing_it": ["Datenexport", "Studienleitung", "Administration"]}

Rules:

* no `study.view` on the study: 404, as if the study did not exist
* `study.view`, but a capability is missing: 403 `missing_capability`
* the capability exists, but the study is deactivated: 403 `study_deactivated`
* the user holds the right, but the API token of the request does not: 403 `token_scope`
* a missing right never answers 401, the client treats 401 as "log in again"
"""

import datetime
from enum import StrEnum
from typing import Any, Dict, List, Optional
import uuid

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse

from medlogserver.access.capabilities import CAPABILITIES, Capability
from medlogserver.access.resolver import TOKEN_PRESET_LABELS, TokenPreset
from medlogserver.access.roles import roles_providing


class DenialReason(StrEnum):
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


class AccessDenied(Exception):
    """A refused action. Rendered by `access_denied_handler` with top level fields."""

    def __init__(
        self,
        detail: str,
        reason: DenialReason,
        status_code: int = status.HTTP_403_FORBIDDEN,
        missing_capability: Optional[Capability] = None,
        roles_providing_it: Optional[List[str]] = None,
        study_deactivated: Optional[bool] = None,
        window_ends_at: Optional[datetime.datetime] = None,
        token_preset: Optional[str] = None,
    ):
        super().__init__(detail)
        self.detail = detail
        self.reason = reason
        self.status_code = status_code
        self.missing_capability = missing_capability
        self.roles_providing_it = roles_providing_it
        self.study_deactivated = study_deactivated
        self.window_ends_at = window_ends_at
        self.token_preset = token_preset

    def to_body(self) -> Dict[str, Any]:
        body: Dict[str, Any] = {"detail": self.detail, "reason": str(self.reason)}
        if self.missing_capability is not None:
            body["missing_capability"] = str(self.missing_capability)
        if self.roles_providing_it is not None:
            body["roles_providing_it"] = self.roles_providing_it
        if self.study_deactivated is not None:
            body["study_deactivated"] = self.study_deactivated
        if self.window_ends_at is not None:
            body["window_ends_at"] = self.window_ends_at.isoformat()
        if self.token_preset is not None:
            body["token_preset"] = self.token_preset
        return body


async def access_denied_handler(request: Request, error: AccessDenied) -> JSONResponse:
    return JSONResponse(status_code=error.status_code, content=error.to_body())


def role_labels_providing(capability: Capability) -> List[str]:
    return [role.label for role in roles_providing(capability)]


def _join_labels(labels: List[str]) -> str:
    if len(labels) <= 1:
        return "".join(labels)
    return ", ".join(labels[:-1]) + " und " + labels[-1]


def missing_capability(capability: Capability, study_name: Optional[str] = None) -> AccessDenied:
    labels = role_labels_providing(capability)
    where = f" in der Studie „{study_name}“" if study_name else ""
    detail = (
        f"Dafür fehlt das Recht „{CAPABILITIES[capability].label}“{where}. "
        f"Das dürfen: {_join_labels(labels)}."
    )
    return AccessDenied(
        detail=detail,
        reason=DenialReason.MISSING_CAPABILITY,
        missing_capability=capability,
        roles_providing_it=labels,
    )


def study_deactivated(study_name: Optional[str]) -> AccessDenied:
    """The caller holds the capability, but the study is deactivated."""
    name = f"„{study_name}“ " if study_name else ""
    return AccessDenied(
        detail=(
            f"Die Studie {name}ist deaktiviert. Das ist erst nach einer Reaktivierung "
            "wieder möglich."
        ),
        reason=DenialReason.STUDY_DEACTIVATED,
        study_deactivated=True,
    )


def capability_only_on_deactivated_studies(capability: Capability) -> AccessDenied:
    """The caller holds the capability, but only on deactivated studies."""
    return AccessDenied(
        detail=(
            f"Alle Studien, in denen Sie das Recht „{CAPABILITIES[capability].label}“ haben, "
            "sind deaktiviert. Das ist erst nach einer Reaktivierung wieder möglich."
        ),
        reason=DenialReason.STUDY_DEACTIVATED,
        study_deactivated=True,
    )


def self_action(detail: str) -> AccessDenied:
    """Rules that forbid acting on oneself, e.g. granting rights to oneself."""
    return AccessDenied(detail=detail, reason=DenialReason.SELF_ACTION)


def study_not_found(study_id: uuid.UUID) -> HTTPException:
    # Deliberately the same answer for "does not exist" and "not visible to you".
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Eine Studie mit der ID {study_id} gibt es nicht.",
    )


def object_not_found(object_with_article: str, object_id) -> HTTPException:
    """An object that does not exist, or does not belong to the study in the path.

    `object_with_article` names the kind of object with its German indefinite article, for
    example "Eine Einnahme": the article depends on the noun, so the caller has to give it.
    """
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"{object_with_article} mit der ID '{object_id}' gibt es in dieser Studie nicht.",
    )


def privileged_target(detail: str) -> AccessDenied:
    """The account may only be changed by an administrator."""
    return AccessDenied(
        detail=detail,
        reason=DenialReason.PRIVILEGED_TARGET,
        roles_providing_it=role_labels_providing(Capability.ACCESS_GRANT_GLOBAL),
    )


def managed_by_identity_provider(detail: str) -> AccessDenied:
    """The right belongs to the identity provider, MedLog does not change it."""
    return AccessDenied(
        detail=detail, reason=DenialReason.MANAGED_BY_IDP, status_code=status.HTTP_409_CONFLICT
    )


def managed_by_configuration(detail: str) -> AccessDenied:
    return AccessDenied(
        detail=detail,
        reason=DenialReason.MANAGED_BY_CONFIG,
        status_code=status.HTTP_409_CONFLICT,
    )


def user_name_reserved_for_configured_admin() -> AccessDenied:
    """An OIDC login with the name of the administrator account from the configuration
    (`ADMIN_USER_NAME`). That account is found by its name alone, so the login would take it
    over. 403 and not 409 like the other configuration refusals: nothing conflicts with a
    change, the login itself is not allowed."""
    return AccessDenied(
        detail=(
            "Dieser Benutzername ist für das lokale Administrationskonto reserviert, das sich "
            "nur mit Benutzername und Passwort anmeldet. Eine Anmeldung über den Identity "
            "Provider ist mit diesem Namen nicht möglich."
        ),
        reason=DenialReason.MANAGED_BY_CONFIG,
    )


def last_admin(detail: str) -> AccessDenied:
    """The action would leave the instance without an active administrator."""
    return AccessDenied(
        detail=detail, reason=DenialReason.LAST_ADMIN, status_code=status.HTTP_409_CONFLICT
    )


# Said with every token refusal: a token can not be widened, only replaced.
_NEW_TOKEN_HINT = (
    "Ein Token mit passender Voreinstellung können Sie in der Token-Verwaltung von MedLog "
    "neu anlegen."
)


def capability_withheld_by_token_preset(
    preset: TokenPreset, capability: Capability, study_name: Optional[str] = None
) -> AccessDenied:
    """The user holds the capability, but the preset of the API token excludes it."""
    where = f" in der Studie „{study_name}“" if study_name else ""
    return AccessDenied(
        detail=(
            f"Dieses API-Token hat die Voreinstellung „{TOKEN_PRESET_LABELS[preset]}“ und "
            f"erlaubt das Recht „{CAPABILITIES[capability].label}“{where} nicht. "
            f"{_NEW_TOKEN_HINT}"
        ),
        reason=DenialReason.TOKEN_SCOPE,
        missing_capability=capability,
        token_preset=str(preset),
    )


def study_outside_token_scope(preset: TokenPreset, study_name: Optional[str]) -> AccessDenied:
    """The user has access to the study, but the API token is limited to other studies."""
    name = f"„{study_name}“" if study_name else "diese Studie"
    return AccessDenied(
        detail=(
            f"Dieses API-Token ist auf ausgewählte Studien beschränkt, {name} gehört nicht "
            f"dazu. {_NEW_TOKEN_HINT}"
        ),
        reason=DenialReason.TOKEN_SCOPE,
        token_preset=str(preset),
    )


def capability_outside_token_studies(preset: TokenPreset, capability: Capability) -> AccessDenied:
    """The user holds the capability in some study, but none of them is in the study list of
    the API token."""
    return AccessDenied(
        detail=(
            "Dieses API-Token ist auf ausgewählte Studien beschränkt. In keiner davon haben Sie "
            f"das Recht „{CAPABILITIES[capability].label}“. {_NEW_TOKEN_HINT}"
        ),
        reason=DenialReason.TOKEN_SCOPE,
        missing_capability=capability,
        token_preset=str(preset),
    )


def instance_capability_withheld_by_token_studies(capability: Capability) -> AccessDenied:
    """The user holds the instance capability, but the API token is limited to studies."""
    return AccessDenied(
        detail=(
            "Dieses API-Token ist auf ausgewählte Studien beschränkt und hat deshalb keine "
            f"Rechte für die ganze Instanz wie „{CAPABILITIES[capability].label}“. "
            f"{_NEW_TOKEN_HINT}"
        ),
        reason=DenialReason.TOKEN_SCOPE,
        missing_capability=capability,
        token_preset=str(TokenPreset.FULL),
    )


def own_grant_beyond_token_studies() -> AccessDenied:
    """An own role on the instance or on all studies, given up with a token limited to
    studies."""
    return AccessDenied(
        detail=(
            "Dieses API-Token ist auf ausgewählte Studien beschränkt und kann deshalb keine "
            "Rollen für die ganze Instanz oder für alle Studien abgeben. Dafür braucht es ein "
            "Token ohne Studienbeschränkung oder eine Anmeldung im Browser."
        ),
        reason=DenialReason.TOKEN_SCOPE,
        token_preset=str(TokenPreset.FULL),
    )


def api_token_refused_on_browser_only_route() -> AccessDenied:
    """Routes that only a browser login may use, such as the API token management. With any
    API token, also one with full access: otherwise a leaked token could create new tokens
    that outlive its own expiry or revocation."""
    return AccessDenied(
        detail=(
            "Das geht nur nach einer Anmeldung im Browser, nicht mit einem API-Token. Melden "
            "Sie sich im Browser bei MedLog an, um API-Tokens zu verwalten."
        ),
        reason=DenialReason.TOKEN_SCOPE,
    )


def account_change_refused_for_token_preset(preset: TokenPreset) -> AccessDenied:
    """A change that needs no capability (the own profile, password or roles) with a token
    whose preset only reads or exports."""
    return AccessDenied(
        detail=(
            f"Dieses API-Token hat die Voreinstellung „{TOKEN_PRESET_LABELS[preset]}“ und darf "
            "Ihr Konto nicht ändern. Dafür braucht es ein Token mit Vollzugriff oder eine "
            "Anmeldung im Browser."
        ),
        reason=DenialReason.TOKEN_SCOPE,
        token_preset=str(preset),
    )
