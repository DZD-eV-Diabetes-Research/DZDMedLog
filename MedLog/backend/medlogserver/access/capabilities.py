"""The fixed list of capabilities the backend enforces.

Capabilities are fixed in code. Roles (see `roles.py`) bundle them. A capability is either
evaluated per study (`CapabilityScope.STUDY`) or once for the whole instance
(`CapabilityScope.INSTANCE`).
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Dict, FrozenSet


class CapabilityScope(StrEnum):
    STUDY = "study"
    INSTANCE = "instance"


class Capability(StrEnum):
    # study scope
    STUDY_VIEW = "study.view"
    DATA_READ = "data.read"
    DATA_WRITE = "data.write"
    DATA_MANAGE = "data.manage"
    EXPORT_RUN = "export.run"
    STUDY_CONFIGURE = "study.configure"
    STUDY_OPEN_ACCESS = "study.open_access"
    ACCESS_MANAGE = "access.manage"
    # instance scope
    STUDY_CREATE = "study.create"
    USER_READ = "user.read"
    USER_MANAGE = "user.manage"
    ACCESS_GRANT_GLOBAL = "access.grant_global"
    SYSTEM_MANAGE = "system.manage"
    AUDIT_READ = "audit.read"


@dataclass(frozen=True)
class CapabilityInfo:
    key: Capability
    scope: CapabilityScope
    # Granted, but not effective while the study is deactivated. The resolver reports such
    # capabilities as suppressed, so the client can explain why an action is not possible.
    blocked_when_study_deactivated: bool
    # German, user facing
    label: str
    description: str


CAPABILITIES: Dict[Capability, CapabilityInfo] = {
    info.key: info
    for info in [
        CapabilityInfo(
            Capability.STUDY_VIEW,
            CapabilityScope.STUDY,
            False,
            "Studie sehen",
            "Studie, Einstellungen und Events sehen, Probanden-IDs prüfen. Keine medizinischen Daten.",
        ),
        CapabilityInfo(
            Capability.DATA_READ,
            CapabilityScope.STUDY,
            False,
            "Daten lesen",
            "Interviews und Einnahmen lesen.",
        ),
        CapabilityInfo(
            Capability.DATA_WRITE,
            CapabilityScope.STUDY,
            True,
            "Daten erfassen",
            "Interviews anlegen, Interviews und Einnahmen der Studie ändern, eigene Interviews "
            "im Zeitfenster löschen, Einnahmen eigener Interviews löschen.",
        ),
        CapabilityInfo(
            Capability.DATA_MANAGE,
            CapabilityScope.STUDY,
            True,
            "Daten verwalten",
            "Beliebige Interviews und Einnahmen der Studie löschen.",
        ),
        CapabilityInfo(
            Capability.EXPORT_RUN,
            CapabilityScope.STUDY,
            False,
            "Daten exportieren",
            "Exporte der Studie anlegen, ansehen und herunterladen.",
        ),
        CapabilityInfo(
            Capability.STUDY_CONFIGURE,
            CapabilityScope.STUDY,
            False,
            "Studie einrichten",
            "Studie bearbeiten, deaktivieren und reaktivieren, Events pflegen.",
        ),
        CapabilityInfo(
            Capability.STUDY_OPEN_ACCESS,
            CapabilityScope.STUDY,
            False,
            "Studie öffnen",
            "Die Studie für alle angemeldeten Benutzer öffnen oder schließen.",
        ),
        CapabilityInfo(
            Capability.ACCESS_MANAGE,
            CapabilityScope.STUDY,
            False,
            "Zugriff vergeben",
            "Zugriff auf die Studie vergeben und entziehen, Verlauf der Studie lesen.",
        ),
        CapabilityInfo(
            Capability.STUDY_CREATE,
            CapabilityScope.INSTANCE,
            False,
            "Studien anlegen",
            "Studien anlegen und klonen.",
        ),
        CapabilityInfo(
            Capability.USER_READ,
            CapabilityScope.INSTANCE,
            False,
            "Benutzer sehen",
            "Alle Benutzerkonten mit E-Mail-Adresse, Rechten und API-Tokens sehen.",
        ),
        CapabilityInfo(
            Capability.USER_MANAGE,
            CapabilityScope.INSTANCE,
            False,
            "Benutzer verwalten",
            "Benutzerkonten anlegen, bearbeiten, (de)aktivieren und Passwörter setzen.",
        ),
        CapabilityInfo(
            Capability.ACCESS_GRANT_GLOBAL,
            CapabilityScope.INSTANCE,
            False,
            "Globale Rechte vergeben",
            "Rollen auf Instanzebene und für alle Studien vergeben und entziehen.",
        ),
        CapabilityInfo(
            Capability.SYSTEM_MANAGE,
            CapabilityScope.INSTANCE,
            False,
            "System verwalten",
            "Medikamentendatenbank aktualisieren und Diagnosefunktionen nutzen.",
        ),
        CapabilityInfo(
            Capability.AUDIT_READ,
            CapabilityScope.INSTANCE,
            False,
            "Verlauf lesen",
            "Den vollständigen Verlauf der Rechteänderungen lesen.",
        ),
    ]
}

STUDY_CAPABILITIES: FrozenSet[Capability] = frozenset(
    capability for capability, info in CAPABILITIES.items() if info.scope == CapabilityScope.STUDY
)
INSTANCE_CAPABILITIES: FrozenSet[Capability] = frozenset(
    capability
    for capability, info in CAPABILITIES.items()
    if info.scope == CapabilityScope.INSTANCE
)
BLOCKED_WHEN_STUDY_DEACTIVATED: FrozenSet[Capability] = frozenset(
    capability for capability, info in CAPABILITIES.items() if info.blocked_when_study_deactivated
)


def is_study_capability(capability: Capability) -> bool:
    return CAPABILITIES[capability].scope == CapabilityScope.STUDY
