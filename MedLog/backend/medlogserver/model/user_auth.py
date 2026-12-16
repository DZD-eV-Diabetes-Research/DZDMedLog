# Basics
from typing import AsyncGenerator, List, Optional, Literal, Sequence, Self, Dict
import secrets
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
import base64
import hashlib
import json
import bcrypt

# Libs
import enum
import uuid
from pydantic import SecretStr
from sqlmodel import Field, Column, Enum, UniqueConstraint, CheckConstraint
import secrets
import datetime

# Internal
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model._base_model import TimestampModel, BaseTable
from medlogserver.model.user import User


log = get_logger()
config = Config()


# API tokens are long random strings (`secrets.token_urlsafe(40)`, 320 bit). Brute forcing
# them is infeasible even against a single SHA-256, so they do not need a slow KDF like
# user chosen passwords do. A fast hash matters here: every API request verifies one.
API_TOKEN_SHA256_HEX_LENGTH = 64


def _hash_api_token(token: str) -> str:
    """Hash the secret part of an API token with SHA-256 (hex digest)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _hash_api_token_legacy_pbkdf2(token: str, salt: bytes, iterations: int = 100000) -> str:
    """The former API token hash (PBKDF2HMAC-SHA256, base64). Only used to verify tokens
    hashed before the switch to SHA-256. They are rehashed on their next successful use."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    hashed = kdf.derive(token.encode())
    return base64.b64encode(hashed).decode()


def _is_legacy_api_token_hash(hashed: str) -> bool:
    # a PBKDF2 hash is 44 base64 chars, a SHA-256 hex digest is 64 hex chars
    return len(hashed) != API_TOKEN_SHA256_HEX_LENGTH


def _verify_api_token(token: str, hashed: str | None, salt: bytes) -> bool:
    """Constant time check of the secret part of an API token against its stored hash."""
    if not token or not hashed:
        return False
    try:
        if _is_legacy_api_token_hash(hashed):
            new_hash = _hash_api_token_legacy_pbkdf2(token, salt)
        else:
            new_hash = _hash_api_token(token)
        return secrets.compare_digest(new_hash, hashed)
    except Exception:
        return False


def split_api_token(token: str) -> tuple[str | None, str]:
    """Split `<api_token_id>.<secret>` into its parts. The id is None if there is no dot."""
    if "." in token:
        token_id, secret = token.split(".", maxsplit=1)
        return token_id, secret
    return None, token


def _generate_fernet_key(input_str: str) -> bytes:
    """
    Deterministically generates a Fernet key from an arbitrary input string.

    Args:
        input_str (str): The input string to derive the key from.

    Returns:
        bytes: A base64-encoded 32-byte key suitable for Fernet.
    """
    # Step 1: Hash the input string to a 32-byte digest
    digest = hashlib.sha256(input_str.encode()).digest()

    # Step 2: Base64-encode the digest to make it Fernet-compatible
    fernet_key = base64.urlsafe_b64encode(digest)

    return fernet_key


fernet = Fernet(_generate_fernet_key(config.AUTH_OIDC_TOKEN_STORAGE_SECRET))


class OidcTokenDecryptionError(Exception):
    """A stored OIDC token could not be decrypted.

    In practice this always means the current `AUTH_OIDC_TOKEN_STORAGE_SECRET`
    differs from the one that was in effect when the token was stored (secret
    added, rotated or auto-generated while the database was kept). The stored
    token is unrecoverable; the affected session/user auth must be wiped and
    the user has to log in again.
    """


API_TOKEN_NAME_MAX_LENGTH = 128


class AllowedAuthSchemeType(str, enum.Enum):
    basic = "basic"
    oidc = "oidc"
    api_token = "api_token"


# UserAuth Models and Table
class _UserAuthBase(BaseTable, table=False):
    user_id: uuid.UUID = Field(foreign_key="user.id")
    auth_source_type: AllowedAuthSchemeType = Field(
        default=AllowedAuthSchemeType.basic,
        sa_column=Column(Enum(AllowedAuthSchemeType, name="allowedauthschemetype")),
    )

    oidc_provider_slug: Optional[str] = Field(index=True, default=None)
    api_token_id: Optional[str] = Field(
        default=None,
        index=True,
        unique=True,
        description="A non hashed/encrypted clear text identifier that is attached to the hashed token. This makes it easier to look up the hased token later",
    )
    api_token_source_user_auth_id: Optional[uuid.UUID] = Field(
        default=None,
        description="The UserAuth that was used to create the api_token. This is used to revoke the token if the parent AuthSource is becoming invalid. `None` for tokens created via the token management endpoints, which are bound to the user instead of a login.",
    )
    api_token_name: Optional[str] = Field(
        default=None,
        max_length=API_TOKEN_NAME_MAX_LENGTH,
        description="A user given name for an api token created via the token management endpoints.",
    )
    expires_at_epoch_time: Optional[int] = Field(
        description="A local password can be attached an experation date after it which the password does not work anymore. If the UserAuth is an oidc token, this is the access_tokens expiration date.",
        default=None,
    )
    scope: Optional[str] = Field(
        default=None,
        description="The scope of a managed API token as JSON, e.g. `{\"preset\": \"read\", \"studies\": [\"*\"]}` (see `access/token_scope.py`). `None` means the full rights of the owner, as for tokens created before presets existed.",
    )
    revoked: Optional[bool] = Field(
        default=False, description="Is the authentikation valid or revoked."
    )


class UserAuthUpdate(BaseTable, table=False):
    basic_password: Optional[SecretStr] = Field(
        default=None,
        min_length=10,
        description="The password of the user. Can be None if user is authorized by external provider. e.g. OIDC",
    )
    oidc_token: Optional[dict] = Field(default=None)
    expires_at_epoch_time: Optional[int] = Field(
        description="A local password can be attached an experation date after it which the password does not work anymore. If the UserAuth is an oidc token, this is the access_tokens expiration date.",
        default=None,
    )


class UserAuthCreate(_UserAuthBase, UserAuthUpdate, table=False):
    oidc_provider_slug: Optional[str] = None
    api_token: Optional[SecretStr] = Field(
        default=None,
        min_length=40,
        description="A token to authenticate against the API. Can be used for machine-to-machine API calls. it will be hashed and not re-callable from the database.",
    )

    def generate_api_token(self):
        # SecretStr keeps the plain token out of reprs, e.g. in log lines or tracebacks
        self.api_token = SecretStr(secrets.token_urlsafe(40))
        self.api_token_id = secrets.token_urlsafe(12)

    def get_api_token(self) -> str:
        return f"{self.api_token_id}.{self.api_token.get_secret_value()}"


class UserAuth(_UserAuthBase, TimestampModel, table=True):
    """This table stores the information of what type a certain user is and how the user can access our application.
    Either a user is of "local"-type and can login with the (hashed) password in this table or a user is external.
    External user are only comming from a OpenID Connect Provider at the moment and are maked as "oidc". Later there maybe "ldap" user as well.
    External users may have an extra table to store further auth informations. For oidc users that table is in medlogserver/db/user_auth_external_oidc_token.py

    Args:
        _UserAuthBase (_type_): _description_
        table (bool, optional): _description_. Defaults to True.

    Raises:
        raise_exception_if_wrong_pw: _description_

    Returns:
        _type_: _description_
    """

    __tablename__ = "user_auth"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4,
        primary_key=True,
        index=True,
        nullable=False,
        unique=True,
        # sa_column_kwargs={"server_default": text("gen_random_uuid()")},
    )
    basic_password_hashed: Optional[str] = Field(
        default=None,
        description="The hashed password of the user.",
    )
    api_token_hashed: Optional[str] = Field(
        default=None,
        description="The hashed api token.",
    )
    salt: bytes = Field(
        default_factory=lambda: bcrypt.gensalt(),
        description="Salt for hashing basic passwords and api tokens",
    )
    oidc_token_encrypted: Optional[str] = Field(default=None)
    api_token_last_used_at: Optional[datetime.datetime] = Field(
        default=None,
        description="Last time (UTC) the api token was presented with the correct secret. Written at most once per `API_TOKEN_LAST_USED_WRITE_INTERVAL`.",
    )

    @property
    def is_managed_api_token(self) -> bool:
        """An api token created via the token management endpoints (issue #198).

        Tokens from the token login endpoints are bound to the login they were created
        with (`api_token_source_user_auth_id`), managed tokens are bound to the user.
        """
        return (
            self.auth_source_type == AllowedAuthSchemeType.api_token
            and self.api_token_source_user_auth_id is None
        )

    @classmethod
    def from_update_or_create_object(
        cls: "UserAuth", input_obj: UserAuthCreate | UserAuthUpdate, user_id=None
    ) -> Self:
        if not hasattr(input_obj, "user_id"):
            raise ValueError(
                f"from_update_or_create_object with a UserAuthUpdate needs to be called with a user_id)"
            )
        input_obj_raw: Dict = input_obj.model_dump(
            exclude=["basic_password", "api_token", "oidc_token"]
        )
        if user_id:
            input_obj_raw = input_obj_raw | {"user_id": user_id}
        result_obj: UserAuth = UserAuth.model_validate(input_obj_raw)
        result_obj.update_secrets(input_obj)
        return result_obj

    def update_secrets(self, input_obj: UserAuthCreate | UserAuthUpdate) -> Self:
        if self.auth_source_type == AllowedAuthSchemeType.basic:
            self.set_password(input_obj.basic_password)
        elif self.auth_source_type == AllowedAuthSchemeType.api_token:
            self.set_api_token(input_obj.api_token)
            self.expires_at_epoch_time = input_obj.expires_at_epoch_time
        elif self.auth_source_type == AllowedAuthSchemeType.oidc:
            self.set_oidc_token(input_obj.oidc_token)
            self.expires_at_epoch_time = input_obj.expires_at_epoch_time

    def set_password(self, password: str | SecretStr):
        if password is None:
            raise ValueError("No password provided")
        unencrypted_pw = password
        if isinstance(password, SecretStr):
            unencrypted_pw = password.get_secret_value()
        if unencrypted_pw == "":
            raise ValueError("No password provided")

        self.basic_password_hashed = bcrypt.hashpw(
            unencrypted_pw.encode("utf-8"), self.salt
        ).decode("utf-8")

    def set_api_token(self, token_unencrypted: str | SecretStr):
        token = token_unencrypted
        if isinstance(token, SecretStr):
            token = token_unencrypted.get_secret_value()
        self.api_token_hashed = _hash_api_token(token)

    def api_token_hash_is_legacy(self) -> bool:
        return self.api_token_hashed is not None and _is_legacy_api_token_hash(
            self.api_token_hashed
        )

    def verify_password(
        self, password: SecretStr | str, raise_exception_if_wrong: Exception = None
    ) -> bool:
        unencrypted_pw = password
        if isinstance(password, SecretStr):
            unencrypted_pw = password.get_secret_value()
        password_correct = bcrypt.checkpw(
            unencrypted_pw.encode("utf-8"),
            self.basic_password_hashed.encode("utf-8"),
        )
        if not password_correct and raise_exception_if_wrong:
            raise raise_exception_if_wrong
        return password_correct

    def verify_api_token(
        self,
        api_token: SecretStr | str | None,
        raise_exception_if_wrong: Exception | None = None,
    ) -> bool:
        if api_token is None:
            return False
        elif isinstance(api_token, SecretStr):
            token: str = api_token.get_secret_value()
        else:
            token = api_token
        _, token = split_api_token(token)  # remove the token id
        token_correct = _verify_api_token(token, self.api_token_hashed, self.salt)
        if not token_correct and raise_exception_if_wrong:
            log.debug("Token verification failed")
            raise raise_exception_if_wrong
        return token_correct

    def set_oidc_token(self, oidc_token: dict):
        """_summary_

        Args:
            oidc_token (dict): {'access_token': 'zsJdwKVSiyGniMBZrGLPZ3r34oqLEAH3SB1GR8RvJt', 'expires_in': 3600, 'id_token': 'eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc....CwX_n25I3YcA', 'refresh_token': 'MLEPBZTHhujkxtb6jxKhrvy2DOpuKPJaqiYRrKl2cmpr8WFY', 'scope': 'openid profile email', 'token_type': 'Bearer', 'expires_at': 1747088696, 'userinfo': {'iss': 'http://localhost:8884', 'aud': ['devdummyid1345'], 'iat': 1747085096, 'exp': 1747088696, 'auth_time': 1747085096, 'nonce': 'H6NTlQYElTLIJs5xS3qR', 'at_hash': 'vYyQAMXUeMQWkiGd2T6Umw', 'sub': 'admin', 'userinfo': {'name': 'admin', 'email': 'admin@test.com', 'given_name': 'Admin Maier', 'groups': ['medlog-admins', 'others', 'icecream-lovers']}}}
        """
        self.oidc_token_encrypted = fernet.encrypt(
            json.dumps(oidc_token).encode()
        ).decode()

    def update_oidc_token(self, oidc_token: Dict):
        """_summary_

        Args:
            oidc_token (Dict): example `{'access_token': 'pnAkhmYYMwyApZCRhDKx41Mvb3daCrOOAlqbICHhzm', 'expires_in': 3600, 'scope': 'openid profile email offline-access', 'token_type': 'Bearer', 'expires_at': 1747088292}`
        """
        old_token = self.get_decrypted_oidc_token()
        old_token = (
            old_token | oidc_token
        )  # merge with old token to not overwrite refresh tokens, on access token update
        self.expires_at_epoch_time = oidc_token["expires_at"]
        self.set_oidc_token(old_token)

    def get_decrypted_oidc_token(self) -> dict:
        if self.oidc_token_encrypted is None:
            raise OidcTokenDecryptionError(
                f"No OIDC token stored for user auth '{self.id}'"
            )
        try:
            return json.loads(fernet.decrypt(self.oidc_token_encrypted).decode())
        except (InvalidToken, ValueError) as e:
            log.warning(
                f"Could not decrypt the stored OIDC token of user auth '{self.id}'. "
                "This usually means AUTH_OIDC_TOKEN_STORAGE_SECRET was changed, added or "
                "auto-generated after the token was stored. The affected user needs to log in again."
            )
            raise OidcTokenDecryptionError(
                f"Could not decrypt the stored OIDC token of user auth '{self.id}'"
            ) from e

    def is_expired(self, leeway_sec: int = 30):
        if self.revoked:
            return True
        if self.expires_at_epoch_time is None:
            return False
        return (
            self.expires_at_epoch_time
            < datetime.datetime.now(tz=datetime.UTC).timestamp() + leeway_sec
        )
