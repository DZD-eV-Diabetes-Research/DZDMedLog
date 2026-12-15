"""How rights are managed on this instance: in MedLog, by the identity provider, or both.

* `ui`: rights are granted in MedLog only.
* `mixed`: grants from the identity provider and manual grants side by side.
* `idp`: the identity provider manages rights. Manual grants are refused, except a time limited
  emergency grant ("break-glass") by an administrator.

The mode is `ACCESS_MANAGEMENT_MODE`; unset, it is translated from the deprecated
`DISABLE_UI_PERMISSION_MANAGEMENT` or derived from the OIDC mappings
(`Config.resolve_access_management_mode`).
"""

from enum import StrEnum
from typing import Optional

from medlogserver.config import Config


class AccessManagementMode(StrEnum):
    UI = "ui"
    MIXED = "mixed"
    IDP = "idp"


def get_access_management_mode(config: Optional[Config] = None) -> AccessManagementMode:
    config = config or Config()
    return AccessManagementMode(config.resolve_access_management_mode())


def get_break_glass_max_days(config: Optional[Config] = None) -> int:
    """The longest an emergency grant in `idp` mode may run (`ACCESS_BREAK_GLASS_MAX_DAYS`)."""
    config = config or Config()
    return config.ACCESS_BREAK_GLASS_MAX_DAYS
