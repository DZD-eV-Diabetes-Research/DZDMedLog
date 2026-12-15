"""Request bodies of the user management routes.

They refuse unknown fields (422): rights are given through the grants API, the account id is
chosen by the server, and (de)activation has its own route, so `roles`, `id` and `deactivated`
are rejected instead of silently ignored.
"""

from typing import Annotated, Optional

from pydantic import ConfigDict, Field, StringConstraints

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

    def to_user_create(self) -> UserCreate:
        return UserCreate(**self.model_dump(exclude={"password"}, exclude_none=True))


class AccountActivation(MedLogBaseApiModel):
    model_config = ConfigDict(extra="forbid")

    deactivated: bool = Field(
        description="`true` deactivates the account: it can no longer log in and its rights "
        "pause. `false` reactivates it with the grants it still holds."
    )
