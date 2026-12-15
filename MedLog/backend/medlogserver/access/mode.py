"""How rights are managed on this instance: in MedLog, by the identity provider, or both.

* `ui`: rights are granted in MedLog only.
* `mixed`: grants from the identity provider and manual grants side by side.
* `idp`: the identity provider manages rights. Manual grants are refused, except a time limited
  emergency grant ("break-glass") by an administrator.

The mode is derived from `DISABLE_UI_PERMISSION_MANAGEMENT`: `true` means `idp`; otherwise
`mixed` when any OpenID Connect provider maps groups to roles or studies, else `ui`.
"""

from enum import StrEnum
from typing import Optional

from medlogserver.config import Config


class AccessManagementMode(StrEnum):
    UI = "ui"
    MIXED = "mixed"
    IDP = "idp"


# The longest an emergency grant in `idp` mode may run.
BREAK_GLASS_MAX_DAYS = 7


def any_oidc_mapping_is_configured(config: Config) -> bool:
    return any(
        bool(provider.ROLE_MAPPING) or bool(provider.STUDY_PERMISSION_MAPPING)
        for provider in (config.AUTH_OIDC_PROVIDERS or [])
    )


def get_access_management_mode(config: Optional[Config] = None) -> AccessManagementMode:
    config = config or Config()
    if config.DISABLE_UI_PERMISSION_MANAGEMENT:
        return AccessManagementMode.IDP
    if any_oidc_mapping_is_configured(config):
        return AccessManagementMode.MIXED
    return AccessManagementMode.UI
