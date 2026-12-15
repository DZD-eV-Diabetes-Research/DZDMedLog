from typing import (
    AsyncGenerator,
    List,
    Optional,
    Literal,
    Sequence,
    Annotated,
    Self,
    Dict,
)

from pydantic import BaseModel, Field

from medlogserver.utils import get_value_from_first_dict_with_key
from medlogserver.config import Config
from medlogserver.log import get_logger


log = get_logger()
config = Config()


class UserInfoOidc(BaseModel):
    provider_slug: str
    sub: str
    email: str
    email_verified: bool = False
    _preferred_username: Optional[str] = None
    _name: Optional[str] = None
    # None: the provider sent no usable groups claim. Not the same as an empty list, which
    # says the user is in no group (and takes away the rights the groups gave).
    groups: Optional[List[str]] = None

    @property
    def preferred_username(self):
        return self._preferred_username if self._preferred_username else self.sub

    @property
    def name(self):
        return self._name if self._name else self.preferred_username

    @classmethod
    def from_raw_userinfo(
        cls, raw_userinfo: Dict, oidc_config: Config.OpenIDConnectProvider
    ) -> Self:
        if "userinfo" in raw_userinfo:
            # in some cases secondary attributes are nested in a inner userinfo dict
            secondary_raw_userinfo = raw_userinfo["userinfo"]
            raw_userinfo = [raw_userinfo, secondary_raw_userinfo]
        else:
            raw_userinfo = [raw_userinfo]
        sub = get_value_from_first_dict_with_key(raw_userinfo, "sub", None)
        email = get_value_from_first_dict_with_key(
            raw_userinfo, oidc_config.USER_MAIL_ATTRIBUTE, None
        )
        email_verified = bool(
            get_value_from_first_dict_with_key(raw_userinfo, "email_verified", False)
        )
        userinfo = UserInfoOidc(
            provider_slug=oidc_config.get_provider_name_slug(),
            sub=sub,
            email=email,
            email_verified=email_verified,
        )
        userinfo._preferred_username = get_value_from_first_dict_with_key(
            raw_userinfo, oidc_config.USER_NAME_ATTRIBUTE, None
        )
        userinfo._name = get_value_from_first_dict_with_key(
            raw_userinfo, oidc_config.USER_DISPLAY_NAME_ATTRIBUTE, None
        )
        userinfo.groups = groups_from_claim(
            get_value_from_first_dict_with_key(
                raw_userinfo, oidc_config.USER_GROUPS_ATTRIBUTE, None
            ),
            claim_name=oidc_config.USER_GROUPS_ATTRIBUTE,
            provider_slug=userinfo.provider_slug,
        )
        return userinfo


def groups_from_claim(value, claim_name: str, provider_slug: str) -> Optional[List[str]]:
    """The groups claim as a list of group names, or None when it is missing or not a list of
    strings. A single string would otherwise be read character by character or matched as a
    substring, so anything but a list of strings counts as missing."""
    if value is None:
        return None
    if isinstance(value, list) and all(isinstance(group, str) for group in value):
        return value
    log.warning(
        f"OIDC provider '{provider_slug}' sent the groups claim '{claim_name}' as "
        f"{type(value).__name__}, expected a list of strings. It is treated as missing."
    )
    return None
