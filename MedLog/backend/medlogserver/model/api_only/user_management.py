"""Request bodies of the user management routes.

They refuse unknown fields (422): rights are given through the grants API, the account id is
chosen by the server, and (de)activation has its own route, so `roles`, `id` and `deactivated`
are rejected instead of silently ignored.
"""

from typing import Annotated, Literal, Optional, Self

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from medlogserver.model._base_model import MedLogBaseApiModel
from medlogserver.model.user import UserCreate, UserUpdateByAdmin, UserUpdateByUser

UserName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=128)]
DisplayName = Annotated[str, StringConstraints(min_length=2, max_length=128)]
Email = Annotated[str, StringConstraints(max_length=320)]


class OwnProfileUpdate(MedLogBaseApiModel):
    model_config = ConfigDict(extra="forbid")

    email: Optional[Email] = Field(default=None, examples=["clara@uni.wroc.pl"])
    display_name: Optional[DisplayName] = Field(default=None, examples=["Clara Immerwahr"])

    def to_user_update(self) -> UserUpdateByUser:
        return UserUpdateByUser(**self.model_dump(exclude_unset=True))


class UserProfileUpdate(OwnProfileUpdate):
    """Changes to another account by user management."""

    is_email_verified: Optional[bool] = None

    def to_user_update(self) -> UserUpdateByAdmin:
        return UserUpdateByAdmin(**self.model_dump(exclude_unset=True))


class UserCreateRequest(MedLogBaseApiModel):
    model_config = ConfigDict(extra="forbid")

    user_name: UserName = Field(examples=["clara.immerwahr"])
    email: Optional[Email] = Field(default=None, examples=["clara@uni.wroc.pl"])
    display_name: Optional[DisplayName] = Field(default=None, examples=["Clara Immerwahr"])
    is_email_verified: bool = False
    password: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Without a password the account can not log in until one is set.",
    )
    expected_auth_source: Optional[Literal["local", "oidc"]] = Field(
        default=None,
        description=(
            "`oidc` creates the account in advance for someone who will log in through an "
            "OpenID Connect provider (pre-registration), so rights can be granted before the "
            "first login. The user name must then be exactly the one MedLog takes from the "
            "provider, including the provider prefix if `PREFIX_USERNAME_WITH_PROVIDER_SLUG` "
            "is set. Such an account gets no password."
        ),
    )

    @model_validator(mode="after")
    def refuse_password_for_identity_provider_accounts(self) -> Self:
        # A password would be a second way into an account the identity provider controls;
        # an administrator can still add one on purpose through the password route.
        if self.expected_auth_source == "oidc" and self.password is not None:
            raise ValueError(
                "Ein Konto für die Anmeldung über OpenID Connect wird ohne Passwort angelegt."
            )
        return self

    def to_user_create(self) -> UserCreate:
        return UserCreate(**self.model_dump(exclude={"password"}, exclude_none=True))


class AccountActivation(MedLogBaseApiModel):
    model_config = ConfigDict(extra="forbid")

    deactivated: bool = Field(
        description="`true` deactivates the account: it can no longer log in and its rights "
        "pause. `false` reactivates it with the grants it still holds."
    )
