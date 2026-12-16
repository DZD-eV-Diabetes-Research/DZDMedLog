from typing import List, Annotated, Optional, Literal, Dict, Tuple
from typing_extensions import Self
from pydantic_settings import (
    BaseSettings,
    SettingsConfigDict,
    PydanticBaseSettingsSource,
    SettingsError,
)
import os
import datetime
import json
from pydantic import (
    Field,
    PrivateAttr,
    SecretStr,
    field_validator,
    StringConstraints,
    model_validator,
)
from urllib.parse import urlparse
import inspect
from pathlib import Path, PurePath
from textwrap import dedent
from medlogserver import config_deprecations
from medlogserver.access.oidc_mapping import ProviderMapping, translate_provider_mapping
from medlogserver.utils import (
    db_url_for_logging,
    get_random_string,
    val_means_true,
    slugify_string,
    normalize_sqlite_url,
)

# Settings that hold a secret as a plain string instead of a `SecretStr`. The
# config dump in the server log masks them (see `Config.dump_for_log()`).
_PLAIN_STRING_SECRET_SETTINGS = ("AUTH_OIDC_TOKEN_STORAGE_SECRET",)

env_file_path = os.environ.get("MEDLOG_DOT_ENV_FILE", Path(__file__).parent / ".env")

# Docker (and Kubernetes via a volume mount) provide secrets as files, one file per
# secret. A file named like a setting (e.g. /run/secrets/SERVER_SESSION_SECRET)
# provides that setting's value. Environment variables and the .env file still win.
DEFAULT_SECRETS_DIR = "/run/secrets"


def resolve_secrets_dir() -> Optional[Path]:
    """The directory to read secret files from, or None if there is none.

    MEDLOG_SECRETS_DIR overrides the Docker default. An explicitly configured directory
    must exist, so a typo fails loudly instead of silently ignoring every secret. The
    default directory is optional because it only exists when secrets are mounted.
    """
    configured = os.environ.get("MEDLOG_SECRETS_DIR")
    if not configured:
        default_dir = Path(DEFAULT_SECRETS_DIR)
        return default_dir if default_dir.is_dir() else None
    secrets_dir = Path(configured).expanduser()
    if not secrets_dir.is_dir():
        raise SettingsError(
            f"MEDLOG_SECRETS_DIR is set to '{configured}', which is not a directory."
        )
    return secrets_dir


# Old names of the OIDC claim settings, still read with a deprecation warning.
OLD_OIDC_CLAIM_SETTING_NAMES = {
    "USER_NAME_ATTRIBUTE": "USER_NAME_CLAIM",
    "USER_DISPLAY_NAME_ATTRIBUTE": "USER_DISPLAY_NAME_CLAIM",
    "USER_MAIL_ATTRIBUTE": "USER_MAIL_CLAIM",
    "USER_GROUPS_ATTRIBUTE": "USER_GROUPS_CLAIM",
}


def keys_naming_setting(data: dict, setting_name: str) -> List[str]:
    """The keys of `data` that name `setting_name` in any case. Provider setting names are
    case-insensitive, so `user_name_attribute` is the old name of USER_NAME_CLAIM too and has
    to be translated, not refused as an unknown setting."""
    return [key for key in data if isinstance(key, str) and key.upper() == setting_name]


class Config(BaseSettings):
    APP_NAME: str = Field(
        default="DZDMedLog",
        description=(
            "Display name of the application. Used in log output, session cookie names, "
            "and health-check responses."
        ),
        examples=["DZDMedLog", "MyMedLog"],
    )
    DOCKER_MODE: bool = Field(
        default=False,
        description=(
            "Set to True when running inside Docker. "
            "Adjusts internal path resolution for provisioning files to use the Docker base directory "
            "defined by the MEDLOG_DOCKER_BASEDIR environment variable (default: /opt/medlog). "
            "The official Dockerfile sets this automatically via ENV DOCKER_MODE=1."
        ),
    )
    FRONTEND_FILES_DIR: str = Field(
        description=(
            "Path to the built Nuxt frontend output directory that contains index.html and all static assets. "
            "This directory is served by the backend as the web client. "
            "In development, run `npm run build` inside the frontend directory to generate it."
        ),
        default=str(
            Path(Path(__file__).parent.parent.parent, "frontend/.output/public")
        ),
        examples=["/opt/medlog/frontend/.output/public", "./frontend/.output/public"],
    )
    LOG_LEVEL: Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"] = Field(
        default="INFO",
        description="Verbosity of the application logger. DEBUG produces the most output; CRITICAL the least.",
    )
    LOG_DISABLE_COLORS: bool = Field(
        description=(
            "If True, log output will have no ANSI color coding. "
            "Useful for log aggregators or terminals that do not support color escape codes."
        ),
        default=False,
    )
    DEMO_MODE: bool = Field(
        default=False,
        description=(
            "If True, the application starts in demonstration mode: "
            "the database is seeded with sample data, and mandatory secrets such as "
            "SERVER_SESSION_SECRET are auto-generated if not provided. "
            "Do not use in production."
        ),
    )

    @model_validator(mode="before")
    def demo_mode(self_data: dict):
        if val_means_true(self_data.get("DEMO_MODE", False)):
            if not self_data.get("SERVER_SESSION_SECRET", None):
                self_data["SERVER_SESSION_SECRET"] = get_random_string(64)
            if not self_data.get("ADMIN_USER_PW", None):
                self_data["ADMIN_USER_PW"] = "adminadmin"
            if not self_data.get("APP_PROVISIONING_DATA_YAML_FILES", None):
                if "DOCKER_MODE" in self_data and bool(self_data["DOCKER_MODE"]):
                    self_data["APP_PROVISIONING_DATA_YAML_FILES"] = [
                        str(
                            Path(
                                os.getenv("MEDLOG_DOCKER_BASEDIR", "/opt/medlog"),
                                "provisioning/database/demo_data/single_study_demo_data.yaml",
                            )
                        )
                    ]
                else:
                    self_data["APP_PROVISIONING_DATA_YAML_FILES"] = [
                        str(
                            Path(
                                Path(__file__).parent.parent,
                                "provisioning_data/demo_data/single_study_demo_data.yaml",
                            )
                        )
                    ]
        return self_data

    DEBUG_SQL: bool = Field(
        default=False,
        description=(
            "If True, the SQLAlchemy engine echoes all generated SQL statements to the log. "
            "Useful for debugging database queries."
        ),
    )
    # Webserver
    SERVER_UVICORN_LOG_LEVEL: Optional[str] = Field(
        default=None,
        description=(
            "Log level for the Uvicorn ASGI server. Accepts the same values as LOG_LEVEL. "
            "If not set, falls back to the value of LOG_LEVEL."
        ),
    )

    SERVER_LISTENING_PORT: int = Field(
        default=8888,
        description="TCP port the Uvicorn server binds to and listens on.",
        examples=[8888, 8080, 80, 443],
    )
    SERVER_LISTENING_HOST: str = Field(
        default="localhost",
        description=(
            "Network interface the Uvicorn server binds to. "
            "Use '0.0.0.0' to accept connections on all interfaces (required in Docker). "
            "Use 'localhost' or '127.0.0.1' to restrict to the local machine only."
        ),
        examples=["0.0.0.0", "localhost", "127.0.0.1", "176.16.8.123"],
    )
    PUBLIC_URL: Optional[str] = Field(
        default=None,
        description=(
            "The URL under which the application is reachable from the outside, including "
            "the scheme and any non-default port. This is the single source of truth for "
            "every generated absolute URL: the OIDC redirect URI, the post-logout redirect "
            "URI and the login endpoints handed to the web client. "
            "Set it to your public address when a reverse proxy terminates TLS in front of "
            "the app - the app only ever sees the plaintext hop from the proxy and cannot "
            "detect the external scheme or hostname on its own. "
            "It is unrelated to SERVER_LISTENING_HOST and SERVER_LISTENING_PORT, which only "
            "say where the process binds its socket. "
            "If left unset it is derived from the deprecated SERVER_PROTOCOL, SERVER_HOSTNAME "
            "and SERVER_LISTENING_PORT settings."
        ),
        examples=[
            "https://medlog.example.com",
            "http://localhost:8888",
            "https://medlog.example.com:8443",
        ],
    )

    # DEPRECATED: replaced by PUBLIC_URL. See medlogserver/config_deprecations.py
    # for the removal checklist.
    SERVER_HOSTNAME: Optional[str] = Field(
        default=None,
        description=(
            "DEPRECATED - use PUBLIC_URL instead. "
            "External hostname or domain name under which the API is publicly reachable. "
            "Still honoured when PUBLIC_URL is unset, and ignored when it is set. "
            "Falls back to 'localhost' when neither is configured."
        ),
        examples=["medlog.example.com", "localhost", "10.0.0.5"],
    )
    # DEPRECATED: replaced by PUBLIC_URL. See medlogserver/config_deprecations.py
    # for the removal checklist.
    SERVER_PROTOCOL: Optional[Literal["http", "https"]] = Field(
        default="http",
        description=(
            "DEPRECATED - use PUBLIC_URL instead. "
            "Protocol used to reach the server from the outside. "
            "Still honoured when PUBLIC_URL is unset, and ignored when it is set."
        ),
        examples=["http", "https"],
    )

    SERVER_TRUSTED_PROXIES: List[str] = Field(
        default=["127.0.0.1", "::1"],
        description=(
            "Peer addresses whose 'X-Forwarded-Proto', 'X-Forwarded-Host' and "
            "'X-Forwarded-For' headers are honoured when building externally visible "
            "URLs such as the OIDC redirect URI. "
            "Accepts single addresses and CIDR networks. "
            "Set this to the address of your reverse proxy - in Docker that is the "
            "proxy container's address on the shared network, not '127.0.0.1'. "
            "The wildcard '*' trusts every peer and must not be used in production, "
            "because then any client can dictate the host and scheme of generated URLs. "
            "Note that PUBLIC_URL already fixes the scheme and hostname without trusting "
            "anyone; this setting additionally corrects the client IP recorded on user "
            "sessions, and lets a proxy serve the app under more than one hostname."
        ),
        examples=[["127.0.0.1", "::1"], ["10.33.0.200"], ["10.33.0.0/24"]],
    )

    SERVER_SESSION_SECRET: SecretStr = Field(
        description=(
            "Secret key used to sign and encrypt browser session cookies. "
            "Must be at least 64 characters long. "
            "Use a cryptographically random string and keep it private — "
            "rotating this value invalidates all active sessions."
        ),
        min_length=64,
    )

    SET_SESSION_COOKIE_SECURE: bool = Field(
        default=True,
        description=(
            "If True, session cookies are only sent over HTTPS (the Secure flag is set). "
            "Set to False for local development over plain HTTP, but never in production."
        ),
    )

    # True when PUBLIC_URL was configured explicitly rather than derived from the
    # deprecated settings. Only an explicit value is authoritative for the
    # hostname; a derived one is only a guess and must never be forced.
    _public_url_is_explicit: bool = PrivateAttr(default=False)
    _config_deprecation_warnings: List[str] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def resolve_public_url(self: Self):
        """Settle the external URL once, so nothing downstream has to guess."""
        # Capture this before assigning below: pydantic adds any attribute we set
        # here to model_fields_set, which would make a derived value look explicit.
        self._public_url_is_explicit = "PUBLIC_URL" in self.model_fields_set

        if self._public_url_is_explicit:
            self.PUBLIC_URL = self.PUBLIC_URL.rstrip("/")
        else:
            # DEPRECATED branch - delete together with config_deprecations.py and
            # make PUBLIC_URL a required field.
            self.PUBLIC_URL = config_deprecations.public_url_from_deprecated_settings(
                self
            )

        self._config_deprecation_warnings = (
            config_deprecations.collect_deprecation_warnings(
                self, public_url_is_explicit=self._public_url_is_explicit
            )
        )
        return self

    @field_validator("PUBLIC_URL")
    @classmethod
    def validate_public_url(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(
                f"PUBLIC_URL must start with 'http://' or 'https://', got '{value}'"
            )
        if not parsed.netloc:
            raise ValueError(f"PUBLIC_URL must include a hostname, got '{value}'")
        if parsed.path.rstrip("/"):
            raise ValueError(
                f"PUBLIC_URL must not contain a path, got '{value}'. "
                f"Serving the app under a sub-path is not supported."
            )
        return value

    def get_server_url(self) -> str:
        """The externally visible base URL, without a trailing slash."""
        return self.PUBLIC_URL

    def get_public_hostname(self) -> Optional[str]:
        """Host (with port, if non-default) of the external URL, or None if derived.

        Returns None when PUBLIC_URL was not configured explicitly: a derived
        value is only a guess at the external hostname, which must never be
        forced onto generated URLs.
        """
        if not self._public_url_is_explicit:
            return None
        return urlparse(self.PUBLIC_URL).netloc

    def get_public_scheme(self) -> str:
        return urlparse(self.PUBLIC_URL).scheme

    def get_config_deprecation_warnings(self) -> List[str]:
        oidc_mapping_warnings = [
            warning
            for provider in (self.AUTH_OIDC_PROVIDERS or [])
            for warning in provider._deprecation_warnings
            + self.get_oidc_provider_mapping(provider).warnings
        ]
        return (
            list(self._config_deprecation_warnings)
            + self._access_management_mode_deprecation_warnings()
            + self._role_name_deprecation_warnings()
            + oidc_mapping_warnings
        )

    CLIENT_URL: Optional[str] = Field(
        default=None,
        description=(
            "URL where the web client is hosted. "
            "Usually the client is bundled with the server and this can be left unset — "
            "it is then derived automatically from PUBLIC_URL."
        ),
        examples=["https://medlog.example.com", "http://localhost:8888"],
    )
    BRANDING_SUPPORT_EMAIL_ADDRESS: Optional[str] = Field(
        default=None,
        description=(
            "Support email address displayed in the web client's help text. "
            "Leave unset to hide the support contact from the UI."
        ),
        examples=["support@example.com"],
    )
    ACCESS_MANAGEMENT_MODE: Optional[Literal["ui", "mixed", "idp"]] = Field(
        default=None,
        description=(
            "Where rights are managed. `ui`: only in MedLog; a ROLE_MAPPING or "
            "STUDY_PERMISSION_MAPPING of an OIDC provider is then a startup error. `mixed`: "
            "rights from the identity provider's groups and rights given in MedLog side by "
            "side. `idp`: the identity provider manages rights; MedLog refuses manual grants "
            "except a time limited emergency grant by an administrator (see "
            "ACCESS_BREAK_GLASS_MAX_DAYS). `idp` needs a ROLE_MAPPING or "
            "STUDY_PERMISSION_MAPPING on at least one OIDC provider and is a startup error "
            "without one, because nobody could then get lasting rights; use `mixed` or `ui` "
            "instead. Unset: `mixed` when any OIDC provider has a mapping, else `ui`. The "
            "groups named by ADMIN_ROLE_NAME and USERMANAGER_ROLE_NAME give their role in "
            "every mode."
        ),
        examples=["mixed", "idp"],
    )
    ACCESS_BREAK_GLASS_MAX_DAYS: int = Field(
        default=7,
        ge=1,
        le=30,
        description=(
            "In ACCESS_MANAGEMENT_MODE `idp`: the longest an emergency grant of an "
            "administrator (through the API or the command `python ./main.py access grant` "
            "inside the container) may run, in days. The command needs `--expires` with the "
            "end of the grant in this mode, also when it reactivates an account with "
            "`--reactivate`."
        ),
        examples=[7],
    )
    DISABLE_UI_PERMISSION_MANAGEMENT: Optional[bool] = Field(
        default=None,
        description=(
            "Deprecated, use ACCESS_MANAGEMENT_MODE. `true` means `idp` when any OIDC "
            "provider has a ROLE_MAPPING or STUDY_PERMISSION_MAPPING, else `mixed`, because "
            "`idp` without a mapping would leave nobody able to get lasting rights. `false` "
            "means `mixed` when any OIDC provider has a mapping, else `ui`. Ignored when "
            "ACCESS_MANAGEMENT_MODE is set. Unlike before, `true` translated to `idp` no "
            "longer only hides the controls in the web client: the API also refuses manual "
            "grants, except emergency grants. Use ACCESS_MANAGEMENT_MODE `mixed` to keep "
            "accepting manual grants through the API."
        ),
        examples=[True],
    )

    @model_validator(mode="after")
    def set_empty_client_url(self: Self):
        if self.CLIENT_URL is None:
            self.CLIENT_URL = str(self.get_server_url())
        return self

    SQL_DATABASE_URL: str = Field(
        default="sqlite+aiosqlite:///./../../../medlog.sqlite",
        examples=[
            "sqlite+aiosqlite:///local.db",  # relative SQLite path -> resolved to absolute
            "sqlite+aiosqlite:////opt/data.db",  # absolute POSIX SQLite path -> preserved
            "sqlite+aiosqlite:///:memory:",  # in-memory SQLite
            "sqlite+aiosqlite:///./local2.sqlite",  # relative async SQLite path
            "postgresql+psycopg://user:pass@localhost:5432/mydb",  # PostgreSQL
        ],
        description=inspect.cleandoc(
            """
        The database URL for the application. Only SQLite (via `sqlite+aiosqlite`)
        and PostgreSQL (via `postgresql+psycopg`) URLs are supported.

        `sqlite+aiosqlite` and `postgresql+psycopg` specify the async DB drivers used
        by SQLAlchemy's async engine. They are required so the application can run
        database operations asynchronously.

        SQLite URL rules (per SQLAlchemy):
        - Relative paths: sqlite+aiosqlite:///relative/path.db  (three slashes '///')
            Example: sqlite+aiosqlite:///local.db -> resolved relative to the main script directory.
        - Absolute POSIX paths: sqlite+aiosqlite:////absolute/path.db  (four slashes '////')
            Example: sqlite+aiosqlite:////opt/data.db -> absolute path preserved.
        - Windows absolute paths: sqlite+aiosqlite:///C:/absolute/path.db
            (drive letters detected automatically).
        - Memory databases: sqlite+aiosqlite:///:memory: remain unchanged.

        Application behavior:
        All SQLite relative paths are automatically resolved to absolute paths
        relative to the main script directory, in contrast to the default SQLAlchemy behavior.

        PostgreSQL URLs follow the standard async SQLAlchemy format:
        postgresql+psycopg://user:password@host:port/dbname

        Other database engines or drivers are not supported.
    """
        ),
    )

    @model_validator(mode="after")
    def normalize_sqllite_db_url(self):
        self.SQL_DATABASE_URL = normalize_sqlite_url(self.SQL_DATABASE_URL)
        return self

    ADMIN_USER_NAME: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            max_length=128,
            min_length=3,
        ),
    ] = Field(
        default="admin",
        description=(
            "User name of the built-in local administrator account. "
            "Must be between 3 and 128 characters. "
            "At every start the account is created if it is missing and holds the `admin` "
            "role from the configuration, which can not be revoked and does not depend on "
            "any role mapping. While the account is deactivated it has no rights; startup "
            "does not reactivate it, the command `python ./main.py access grant --user NAME "
            "--role admin --reason '...' --reactivate` inside the container does (in "
            "ACCESS_MANAGEMENT_MODE `idp` with `--expires`, see ACCESS_BREAK_GLASS_MAX_DAYS). "
            "An OIDC login that results in this user name is refused, so an "
            "account of the same name at the identity provider can not log into it. After "
            "a change of this setting the previous account keeps its login and other "
            "grants, but loses the `admin` role from the configuration."
        ),
        examples=["admin", "medlog-admin"],
    )
    ADMIN_USER_PW: SecretStr = Field(
        description=(
            "Password for the built-in administrator account. "
            "Required unless DEMO_MODE is True (which sets it to 'adminadmin'). "
            "Choose a strong password for any non-demo deployment."
        ),
    )
    ADMIN_USER_EMAIL: Optional[str] = Field(
        default=None,
        description="Email address for the built-in administrator account. Optional.",
        examples=["admin@example.com"],
    )
    ADMIN_ROLE_NAME: str = Field(
        default="medlog-admin",
        description=(
            "Deprecated. Name of the OIDC group that gives the `admin` role at every login, in "
            "every ACCESS_MANAGEMENT_MODE, and the old role name that the upgrade translated "
            "into the `admin` role. Prefer an explicit ROLE_MAPPING entry such as "
            '`{"my-admins": ["admin"]}`. Setting it explicitly gives a deprecation warning. '
            "When upgrading: keep the old value unchanged until the first start of the new "
            "version has migrated the rights, because the migration reads it to decide which "
            "stored roles were admin roles; move to role keys in ROLE_MAPPING only afterwards."
        ),
        examples=["medlog-admin", "app-admin"],
    )
    USERMANAGER_ROLE_NAME: str = Field(
        default="medlog-user-manager",
        description=(
            "Deprecated. Name of the OIDC group that gives the `user_manager` role at every "
            "login, in every ACCESS_MANAGEMENT_MODE, and the old role name that the upgrade "
            "translated into the `user_manager` role. Prefer an explicit ROLE_MAPPING entry such "
            'as `{"my-user-managers": ["user_manager"]}`. Setting it explicitly gives a '
            "deprecation warning. When upgrading: keep the old value unchanged until the first "
            "start of the new version has migrated the rights, because the migration reads it "
            "to decide which stored roles were user manager roles; move to role keys in "
            "ROLE_MAPPING only afterwards."
        ),
        examples=["medlog-user-manager", "user-admin"],
    )
    BACKGROUND_WORKER_START_IN_EXTRA_PROCESS: bool = Field(
        default=True,
        description=(
            "If True, the background worker (responsible for drug data imports, provisioning, etc.) "
            "is launched automatically alongside the web server in a separate OS process. "
            "If False, the worker is not started — you must run a second instance manually "
            "using the dedicated worker entry point."
        ),
    )
    BACKGROUND_WORKER_TIDY_UP_FINISHED_JOBS_AFTER_N_MIN: Optional[int] = Field(
        description=(
            "How many minutes to keep completed background job records in the database before deleting them. "
            "Keeping records for a while is useful for debugging. "
            "Set to None to retain finished job records indefinitely."
        ),
        default=60 * 24 * 1,
    )
    APP_PROVISIONING_DATA_YAML_FILES: Optional[List[str]] = Field(
        default_factory=list,
        description=(
            "List of absolute paths to YAML files whose content is deserialized into MedLog models "
            "and loaded into the database on startup. "
            "Use this to pre-populate studies, users, or other entities in a fresh deployment. "
            "At every start each entry is created if it is missing and left alone otherwise. "
            "Rights are given as entries of `medlogserver.model.access_grant.AccessGrantProvisioning` "
            "(`user_id`, `role`, `scope`, and `study_id` for the scope `study`); they get the "
            "source `provisioning`. A grant revoked in MedLog is given again at the next start "
            "while it is in the file. The old forms (`roles` on users, `StudyPermisson` entries) "
            "and any entry that can not be loaded stop the start with a message. "
            "See `provisioning_data/demo_data/single_study_demo_data.yaml` for an example. "
            "In DEMO_MODE a sample dataset is added automatically."
        ),
        examples=[
            ["/opt/medlog/provisioning/my_study.yaml"],
            ["./provisioning_data/demo_data/single_study_demo_data.yaml"],
        ],
    )

    APP_PROVISIONING_DEFAULT_DATA_YAML_FILE: str = Field(
        description=(
            "Path to the built-in default data YAML file that is always loaded into the database on startup. "
            "It contains baseline background jobs, vocabularies, and system defaults required for the app to function. "
            "Under normal circumstances you do not need to change this. "
            "To provision custom data such as studies, use APP_PROVISIONING_DATA_YAML_FILES instead."
        ),
        default=str(Path(Path(__file__).parent, "default_data.yaml")),
    )

    APP_STUDY_PERMISSION_SYSTEM_DISABLED_BY_DEFAULT: bool = Field(
        default=False,
        description=(
            "If True, all users can access all newly created studies and edit interviews "
            "without being explicitly granted permissions. "
            "Useful for small, trusted deployments where fine-grained access control is not needed. "
            "Has no effect on existing studies — only newly created studies inherit this default."
        ),
    )

    AUTH_BASIC_LOGIN_IS_ENABLED: bool = Field(
        default=True,
        description=(
            "Allow users with locally stored credentials (username + password) to log in. "
            "Disable when authentication is handled entirely by an external OIDC provider "
            "and you want to prevent direct password-based logins."
        ),
    )
    AUTH_BASIC_USER_DB_REGISTER_ENABLED: Literal[False] = Field(
        default=False,
        description=(
            "NOT YET IMPLEMENTED. Placeholder for a future self-registration feature. "
            "Self-registration of users is currently not supported; "
            "this field is locked to False and cannot be enabled."
        ),
    )

    API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES: Optional[int] = Field(
        default=60 * 24 * 7,  # one week
        description=(
            "How many minutes an API access token remains valid after it is issued. "
            "Applies to tokens created via the token login endpoints (`/api/auth/basic/login/token`). "
            "Tokens created in the token management UI use `API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS` "
            "and `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS` instead. "
            "Set to None for tokens that never expire (not recommended for production)."
        ),
        examples=[60, 1440, 10080],
    )

    API_TOKEN_MANAGEMENT_ENABLED: bool = Field(
        default=False,
        description=(
            "Allow logged-in users to create, list and revoke their own long-lived API tokens "
            "(endpoints under `/api/user/me/api-token`), e.g. to use the MedLog API from external scripts. "
            "The tokens are bound to the user, not to the login they were created with, "
            "so they keep working after a logout and for OIDC users. "
            "They stop working when they expire, get revoked (by the user or a user manager) or the user is deactivated. "
            "Switching this off again also rejects all tokens created while it was on, until it is switched back on. "
            "Tokens can only be managed from a browser session, never with an API token. "
            "Does not affect the token login endpoints."
        ),
    )

    API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS: Optional[int] = Field(
        default=30,
        ge=1,
        le=3650,
        description=(
            "Lifetime in days a managed API token gets when the user does not choose one. "
            "Must not exceed `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS`. "
            "Set to None to create non-expiring tokens by default, "
            "which requires `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS` to be None as well."
        ),
        examples=[7, 30, 90],
    )

    API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS: Optional[int] = Field(
        default=365,
        ge=1,
        le=3650,
        description=(
            "The longest lifetime in days a user may choose for a managed API token. "
            "Set to None to allow tokens without any expiry date (not recommended for production). "
            "Even then a chosen lifetime can not exceed 3650 days."
        ),
        examples=[90, 365],
    )

    API_TOKEN_MANAGEMENT_MAX_TOKENS_PER_USER: Optional[int] = Field(
        default=20,
        ge=1,
        description=(
            "How many unexpired managed API tokens one user may have at the same time. "
            "Tokens from the token login endpoints do not count. Set to None for no limit."
        ),
        examples=[5, 20],
    )

    API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS: Optional[int] = Field(
        default=30,
        ge=1,
        description=(
            "Managed API tokens of a user who logs in via OpenID Connect stop authenticating when "
            "the user's last OIDC login is older than this many days. They work again after the next login. "
            "Roles and study permissions of OIDC users are only synced from the provider at login, and "
            "MedLog does not learn when a user is removed from the provider. Without this limit a token "
            "would keep the access the user had at the last login until the token expires. "
            "Set to None to disable the check (tokens then keep working until they expire, are revoked "
            "or the user is deactivated in MedLog). Users without any OIDC login are not affected."
        ),
        examples=[7, 30, 90],
    )

    @model_validator(mode="after")
    def validate_api_token_management_expiry(self: Self):
        max_days = self.API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS
        default_days = self.API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS
        if max_days is not None and (default_days is None or default_days > max_days):
            raise ValueError(
                f"API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS ({default_days}) must not exceed "
                f"API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS ({max_days})."
            )
        return self

    AUTH_OIDC_EXPIRED_LOGIN_RETENTION_MINUTES: int = Field(
        default=60 * 24 * 30,  # 30 days
        ge=0,
        description=(
            "How many minutes an OpenID Connect login is kept after its access token expired. "
            "While it is kept, a browser session can still renew the access token with the stored refresh token, "
            "so the user stays logged in. After that the background token cleaner deletes the login, its sessions "
            "and the API tokens derived from it, and the user has to log in again. "
            "Set this to at least the refresh token lifetime of your OIDC provider. "
            "`0` deletes a login as soon as its access token expired, so users have to log in again whenever that happens."
        ),
        examples=[60 * 24, 60 * 24 * 30],
    )

    AUTH_MERGE_USERS_FROM_DIFFERENT_PROVIDERS: bool = Field(
        default=True,
        description=(
            "NOT YET IMPLEMENTED. Placeholder for a future cross-provider user-merge feature. "
            "When implemented: if True, a user authenticating via a different provider but with the same "
            "username as an existing account will be merged into that account. "
            "If False, a duplicate username from a second provider will raise an error. "
            "Currently has no effect."
        ),
    )

    class OpenIDConnectProvider(BaseSettings):
        ENABLED: bool = Field(
            default=False,
            description=(
                "Only adds the origin of the provider's CONFIGURATION_ENDPOINT to the CORS "
                "allow list. Login and group sync apply to every provider in "
                "AUTH_OIDC_PROVIDERS, whatever this value. Remove a provider from the list to "
                "switch it off."
            ),
        )
        PROVIDER_DISPLAY_NAME: str = Field(
            description=(
                "Display name shown on the login page for this provider. "
                "Must be unique across all configured OIDC providers."
            ),
            default="My OpenID Connect Login",
            examples=["Keycloak", "Azure AD", "Google"],
        )

        def get_provider_name_slug(self):
            return slugify_string(self.PROVIDER_DISPLAY_NAME)

        def get_medlog_user_name(self, preferred_username: str) -> str:
            """The MedLog user name of an account of this provider. Accounts are linked to
            the identity provider by this name, at the first login and at every later one."""
            if self.PREFIX_USERNAME_WITH_PROVIDER_SLUG:
                return f"{self.get_provider_name_slug()}_{preferred_username}"
            return preferred_username

        AUTO_LOGIN: Optional[bool] = Field(
            default=False,
            description=(
                "If True, the client immediately redirects to this provider's login page "
                "instead of showing MedLog's own login form. "
                "Only meaningful when exactly one OIDC provider is configured."
            ),
        )
        CONFIGURATION_ENDPOINT: str = Field(
            description=(
                "OpenID Connect discovery document URL of the provider (the 'well-known' endpoint). "
                "MedLog fetches the authorization, token, and JWKS endpoints from this URL automatically."
            ),
            examples=[
                "https://keycloak.example.com/realms/myrealm/.well-known/openid-configuration",
                "https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration",
            ],
        )
        CLIENT_ID: str = Field(
            description="Client ID registered for MedLog in the OIDC provider.",
            examples=["medlog-client", "abc123xyz"],
        )
        CLIENT_SECRET: SecretStr = Field(
            description="Client secret registered for MedLog in the OIDC provider. Keep this value private.",
        )
        SCOPES: List[str] = Field(
            default=["openid", "profile", "email", "offline_access"],
            description=(
                "OAuth2/OIDC scopes to request from the provider. "
                "The 'offline_access' scope requests a refresh token, which keeps the session alive "
                "without requiring the user to log in again after the access token expires. "
                "Remove it if your provider does not support refresh tokens."
            ),
            examples=[["openid", "profile", "email", "offline_access"]],
        )

        def get_scopes_as_string(self):
            return " ".join(self.SCOPES)

        USER_NAME_CLAIM: str = Field(
            description=(
                "Claim in the OIDC ID token that contains the unique, stable username used as "
                "the MedLog account identifier. This value must be unique per user and must not "
                "change over time. Formerly USER_NAME_ATTRIBUTE, which is still read with a "
                "warning."
            ),
            default="preferred_username",
            examples=["preferred_username", "sub", "upn"],
        )
        USER_DISPLAY_NAME_CLAIM: str = Field(
            description=(
                "Claim in the OIDC ID token used as the user's display name in the MedLog UI. "
                "Note: the default 'display_name' is not a standard OIDC claim; common "
                "alternatives are 'name' or 'given_name'. Formerly USER_DISPLAY_NAME_ATTRIBUTE, "
                "which is still read with a warning."
            ),
            default="display_name",
            examples=["display_name", "name", "given_name"],
        )
        USER_MAIL_CLAIM: str = Field(
            description=(
                "Claim in the OIDC ID token that contains the user's email address. Formerly "
                "USER_MAIL_ATTRIBUTE, which is still read with a warning."
            ),
            default="email",
            examples=["email"],
        )
        USER_GROUPS_CLAIM: str = Field(
            description=(
                "Claim in the OIDC ID token or userinfo that contains the list of groups the "
                "user belongs to. Used for ROLE_MAPPING and STUDY_PERMISSION_MAPPING. The name "
                "varies by provider, common values are 'groups' or 'roles'. Anything but a list "
                "of strings counts as a missing claim. Formerly USER_GROUPS_ATTRIBUTE, which is "
                "still read with a warning."
            ),
            default="groups",
            examples=["groups", "roles", "cognito:groups"],
        )

        _deprecation_warnings: List[str] = PrivateAttr(default_factory=list)

        @model_validator(mode="wrap")
        @classmethod
        def accept_old_claim_setting_names(cls, data, handler):
            """The `*_ATTRIBUTE` names of the claim settings are still read. The value moves
            to the `*_CLAIM` name, with a warning; two different values stop the start, since
            the name claim decides which account a login lands in."""
            warnings = []
            if isinstance(data, dict):
                data = dict(data)
                provider_name = next(
                    (data[key] for key in keys_naming_setting(data, "PROVIDER_DISPLAY_NAME")), "?"
                )
                for old_name, new_name in OLD_OIDC_CLAIM_SETTING_NAMES.items():
                    for old_key in keys_naming_setting(data, old_name):
                        old_value = data.pop(old_key)
                        new_keys = keys_naming_setting(data, new_name)
                        for new_key in new_keys:
                            if data[new_key] != old_value:
                                raise ValueError(
                                    f"AUTH_OIDC_PROVIDERS: provider '{provider_name}' sets "
                                    f"both {old_key} ('{old_value}') and {new_key} "
                                    f"('{data[new_key]}'). {old_key} is the deprecated name "
                                    f"of {new_name}: keep only {new_name}."
                                )
                        if not new_keys:
                            data[new_name] = old_value
                        warnings.append(
                            f"AUTH_OIDC_PROVIDERS: provider '{provider_name}': {old_key} is "
                            f"deprecated, rename it to {new_name}."
                        )
            provider = handler(data)
            provider._deprecation_warnings = warnings
            return provider

        AUTO_CREATE_AUTHORIZED_USER: bool = Field(
            default=True,
            description=(
                "If True, a new MedLog user account is created automatically on the first login "
                "via this OIDC provider when no matching local account exists. "
                "If False, only users that already have a local account can log in via OIDC. "
                "An OIDC login uses the existing account with the same user name. If that "
                "account has a password, never logged in via OIDC and was not created in "
                "advance for OIDC (`expected_auth_source` `oidc`), the first OIDC login takes "
                "it over: its password, its managed API tokens and its manually given roles "
                "beyond single studies (scope `instance` and `all_studies`) are removed and "
                "recorded in the audit log; its study roles stay. A manual admin role stays "
                "if the instance would otherwise have no active administrator. The roles from "
                "the provider's groups apply right after."
            ),
        )
        AUTO_CREATE_STUDY_FROM_MAPPING: bool = Field(
            default=False,
            description=(
                "If a study referenced in STUDY_PERMISSION_MAPPING does not exist in the "
                "database, create it automatically on the first OIDC login that triggers "
                "the mapping. Useful when studies are managed entirely via the OIDC "
                "configuration. Default is False: missing studies produce a warning and "
                "are skipped."
            ),
        )
        RESYNC_GROUPS_ON_REFRESH: bool = Field(
            default=True,
            description=(
                "Apply ROLE_MAPPING and STUDY_PERMISSION_MAPPING again whenever MedLog renews "
                "the access token of a browser session at this provider, not only at login. "
                "The groups are read from the ID token of the renewal, or from the userinfo "
                "endpoint when it has none. A user removed from a group in the identity "
                "provider then loses the rights of that group within one access token "
                "lifetime instead of at the next login. A renewal without a usable groups "
                "claim changes nothing. Set to false to sync the groups at login only."
            ),
        )
        PREFIX_USERNAME_WITH_PROVIDER_SLUG: bool = Field(
            default=False,
            description=(
                "If True, the provider's URL-safe slug is prepended to usernames from this provider "
                "(e.g. 'keycloak_john.doe'). An account created in advance for a user of this provider needs this prefix in its user name too. "
                "Prevents username collisions when multiple OIDC providers are configured "
                "and users from different providers could share the same username."
            ),
        )
        ROLE_MAPPING: Dict[str, List[str]] = Field(
            default_factory=dict,
            description=(
                "Maps OIDC groups to MedLog roles. Each key is an OIDC group name; the value is a "
                "list of role keys: the instance roles admin, user_manager, study_coordinator, or "
                "the study roles viewer, interviewer, exporter, study_admin, which then apply to "
                "all studies, including studies created later. "
                "The old role names configured in ADMIN_ROLE_NAME and USERMANAGER_ROLE_NAME are "
                "still accepted and translated, with a warning at startup. "
                "Any other value stops the server at startup. "
                "Roles from this mapping are given and taken away at every login of the user "
                "(and when the session is renewed), MedLog never changes roles given by hand."
            ),
            examples=[{"oidc_appadmins": ["admin"], "oidc_exporters": ["exporter"]}],
        )
        STUDY_PERMISSION_MAPPING: Dict[str, Dict[str, List[str]]] = Field(
            default_factory=dict,
            description=(
                "Maps OIDC groups to roles on single studies. "
                "The top-level key is the study key (shown in the study settings); each inner key "
                "is an OIDC group name; the value is a list of study role keys: viewer, "
                "interviewer, exporter, study_admin. "
                "A study display name as top-level key and the old flags is_study_viewer, "
                "is_study_interviewer, is_study_admin are still accepted and translated, with a "
                "warning (the flags of one group become the role of the highest flag). "
                "Any other value stops the server at startup. "
                "When upgrading: keep an old mapping unchanged until the first start of the new "
                "version has migrated the rights, because the migration reads it to record "
                "which provider may later update or take back the study rights it gave; move to "
                "study keys and role keys only afterwards."
            ),
            examples=[
                dedent("""{
                            "my-study": {
                                "medlog-oidc-group-interviewer": ["interviewer"],
                                "medlog-oidc-group-exporter": ["exporter"],
                                "medlog-oidc-group-admin": ["study_admin"]
                            }
                            }
                       """)
            ],
        )

    AUTH_OIDC_TOKEN_STORAGE_SECRET: Optional[str] = Field(
        description=(
            "Secret string used to encrypt OIDC access and refresh tokens before storing them in the database. "
            "Required when AUTH_OIDC_PROVIDERS is non-empty — provide a long random string and keep it stable across restarts. "
            "Rotating this value invalidates all stored OIDC tokens and forces all OIDC users to re-authenticate. "
            "If no OIDC providers are configured, this value is auto-generated (tokens are never stored in that case)."
        ),
        default=None,
    )
    AUTH_OIDC_MAX_SESSION_AGE_HOURS: Optional[int] = Field(
        default=None,
        gt=0,
        description=(
            "Browser sessions and login tokens from an OpenID Connect login end this many hours "
            "after that login, even while the provider keeps renewing the access token. The "
            "user then has to log in again. Unset (the default): such a session lasts as long "
            "as the provider renews it. Password logins and managed API tokens are not "
            "affected (for the latter see API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS)."
        ),
        examples=[8, 24],
    )
    AUTH_OIDC_PROVIDERS: Optional[List[OpenIDConnectProvider]] = Field(
        description=(
            "List of OpenID Connect (OIDC) provider configurations for federated authentication. "
            "Each entry represents one external identity provider (e.g. Keycloak, Azure AD). "
            "Leave empty to use only local username/password login."
        ),
        default_factory=list,
    )

    @model_validator(mode="before")
    def oidc_provider_values_from_secret_files(self_data: dict):
        """Fill unset OIDC provider values from secret files.

        AUTH_OIDC_PROVIDERS is a list, and pydantic-settings can only read a list as one
        JSON value. To keep e.g. CLIENT_SECRET out of that JSON, a single provider value
        can come from a secret file named `AUTH_OIDC_PROVIDERS__<list index>__<FIELD>`,
        e.g. `AUTH_OIDC_PROVIDERS__0__CLIENT_SECRET`. A value present in the JSON wins.
        """
        providers = self_data.get("AUTH_OIDC_PROVIDERS")
        if not isinstance(providers, list):
            return self_data
        secrets_dir = resolve_secrets_dir()
        if secrets_dir is None:
            return self_data
        # Setting names are case-insensitive, like the environment variables.
        secret_files = {
            f.name.upper(): f for f in secrets_dir.iterdir() if f.is_file()
        }
        for index, provider in enumerate(providers):
            if not isinstance(provider, dict):
                continue
            for field_name in [
                *Config.OpenIDConnectProvider.model_fields,
                *OLD_OIDC_CLAIM_SETTING_NAMES,
            ]:
                if field_name in provider:
                    continue
                secret_file = secret_files.get(
                    f"AUTH_OIDC_PROVIDERS__{index}__{field_name}"
                )
                if secret_file is not None:
                    provider[field_name] = secret_file.read_text(
                        encoding="utf-8"
                    ).strip()
        return self_data

    @model_validator(mode="after")
    def validate_oidc_token_storage_secret(self: Self):
        if self.AUTH_OIDC_TOKEN_STORAGE_SECRET is None:
            if self.AUTH_OIDC_PROVIDERS:
                raise ValueError(
                    "AUTH_OIDC_TOKEN_STORAGE_SECRET must be set when AUTH_OIDC_PROVIDERS is configured. "
                    "Provide a long random string (64+ characters)."
                )
            self.AUTH_OIDC_TOKEN_STORAGE_SECRET = get_random_string(64)
        return self

    def dump_for_log(self) -> dict:
        """The settings as a JSON compatible dict for the config dump in the server
        log, without secrets.

        Pydantic dumps `SecretStr` values as `**********`. The settings that hold a
        secret as a plain string are masked the same way, and SQL_DATABASE_URL is
        shown with its password masked (or not at all, see `db_url_for_logging()`).
        """
        dump = json.loads(self.model_dump_json())
        for name in _PLAIN_STRING_SECRET_SETTINGS:
            if dump.get(name) is not None:
                dump[name] = "**********"
        dump["SQL_DATABASE_URL"] = (
            db_url_for_logging(self.SQL_DATABASE_URL) or "(not shown)"
        )
        return dump

    @field_validator("AUTH_OIDC_PROVIDERS")
    def unique_provider_names(cls, AUTH_OIDC_PROVIDERS: List[OpenIDConnectProvider]):
        names = [prov.get_provider_name_slug() for prov in AUTH_OIDC_PROVIDERS]
        if len(set(names)) < len(AUTH_OIDC_PROVIDERS):
            raise ValueError(
                f"AUTH_OIDC_PROVIDERS config error. `PROVIDER_DISPLAY_NAME` must result in unique slugs accross all OIDC-provider entries. OIDC Provider Slugs:  {names}"
            )
        return AUTH_OIDC_PROVIDERS

    def get_oidc_provider_mapping(self, provider: OpenIDConnectProvider) -> ProviderMapping:
        """ROLE_MAPPING and STUDY_PERMISSION_MAPPING of `provider`, translated into roles.

        Raises `OidcMappingError` for a value that names no role; `validate_oidc_mappings`
        does that once at startup, so later calls do not fail.
        """
        return translate_provider_mapping(
            provider_name=provider.PROVIDER_DISPLAY_NAME,
            provider_slug=provider.get_provider_name_slug(),
            role_mapping=provider.ROLE_MAPPING,
            study_permission_mapping=provider.STUDY_PERMISSION_MAPPING,
            admin_role_name=self.ADMIN_ROLE_NAME,
            usermanager_role_name=self.USERMANAGER_ROLE_NAME,
        )

    @model_validator(mode="after")
    def validate_oidc_mappings(self: Self):
        """Refuse to start with a mapping value that names no role. A silently ignored value
        would leave people without the access the configuration promises, or with more."""
        for provider in self.AUTH_OIDC_PROVIDERS or []:
            self.get_oidc_provider_mapping(provider)
        return self

    # Both OIDC helpers below intentionally ignore `OpenIDConnectProvider.ENABLED`:
    # that flag currently only narrows the CORS origins (app.py), while the login route
    # and the OIDC grant sync act on every *configured* provider. The flags
    # answer "will OIDC overwrite this?", so they must follow the mappings that are
    # actually applied.
    def any_oidc_mapping_is_configured(self) -> bool:
        """True if any OIDC provider has a non-empty ROLE_MAPPING or STUDY_PERMISSION_MAPPING."""
        return bool(self._providers_with_a_mapping())

    def _providers_with_a_mapping(self) -> List[str]:
        return [
            provider.PROVIDER_DISPLAY_NAME
            for provider in (self.AUTH_OIDC_PROVIDERS or [])
            if provider.ROLE_MAPPING or provider.STUDY_PERMISSION_MAPPING
        ]

    def _quoted_providers_with_a_mapping(self) -> str:
        return ", ".join(repr(name) for name in self._providers_with_a_mapping())

    def resolve_access_management_mode(self) -> str:
        """`ui`, `mixed` or `idp`: ACCESS_MANAGEMENT_MODE, else translated from the old
        DISABLE_UI_PERMISSION_MANAGEMENT, else derived from the mappings. The translation
        never gives `ui` while a mapping exists, and never `idp` without one."""
        if self.ACCESS_MANAGEMENT_MODE is not None:
            return self.ACCESS_MANAGEMENT_MODE
        has_mapping = self.any_oidc_mapping_is_configured()
        if self.DISABLE_UI_PERMISSION_MANAGEMENT:
            # Without a mapping, idp mode would leave only emergency grants that run out; the
            # old flag never closed the API, so the open `mixed` mode is the safe translation.
            return "idp" if has_mapping else "mixed"
        return "mixed" if has_mapping else "ui"

    def is_ui_permission_management_disabled(self) -> bool:
        """For the web client: hide the controls for managing rights, which is the case
        exactly in `idp` mode."""
        return self.resolve_access_management_mode() == "idp"

    def _access_management_mode_deprecation_warnings(self) -> List[str]:
        if self.DISABLE_UI_PERMISSION_MANAGEMENT is None:
            return []
        if self.ACCESS_MANAGEMENT_MODE is not None:
            return [
                "DISABLE_UI_PERMISSION_MANAGEMENT is deprecated and ignored, because "
                "ACCESS_MANAGEMENT_MODE is set. Remove DISABLE_UI_PERMISSION_MANAGEMENT."
            ]
        if self.DISABLE_UI_PERMISSION_MANAGEMENT and self.any_oidc_mapping_is_configured():
            # The old flag only hid the controls in the web client; idp mode also closes the
            # API, so operators who relied on API access must learn about it here.
            return [
                "DISABLE_UI_PERMISSION_MANAGEMENT=true is deprecated and became "
                "ACCESS_MANAGEMENT_MODE=idp, because the OIDC provider(s) "
                f"{self._quoted_providers_with_a_mapping()} map groups to rights. Unlike "
                "before, idp mode also refuses manual grants through the API, except emergency "
                "grants. Set ACCESS_MANAGEMENT_MODE=idp to keep this, or "
                "ACCESS_MANAGEMENT_MODE=mixed to keep accepting manual grants through the API "
                "(the web client then shows the controls for managing rights)."
            ]
        if self.DISABLE_UI_PERMISSION_MANAGEMENT:
            return [
                "DISABLE_UI_PERMISSION_MANAGEMENT=true is deprecated and became "
                "ACCESS_MANAGEMENT_MODE=mixed, not idp, because no OIDC provider maps groups to "
                "rights (ROLE_MAPPING or STUDY_PERMISSION_MAPPING): in idp mode nobody could "
                "then get lasting rights. Rights are managed in MedLog, and the web client now "
                "shows the controls for managing them again. Replace the setting with "
                "ACCESS_MANAGEMENT_MODE=mixed, or ACCESS_MANAGEMENT_MODE=idp together with a "
                "mapping."
            ]
        return [
            "DISABLE_UI_PERMISSION_MANAGEMENT is deprecated. Replace it with "
            f"ACCESS_MANAGEMENT_MODE={self.resolve_access_management_mode()}, which keeps the "
            "current behaviour."
        ]

    def _role_name_deprecation_warnings(self) -> List[str]:
        """Only an explicitly set name warns: the defaults keep naming the implicit groups."""
        return [
            f"{setting} is deprecated. It still names the OIDC group that gives the "
            f"{role} role at every login, and the old role name the upgrade translated. Map "
            f'that group in ROLE_MAPPING instead, e.g. {{"{getattr(self, setting)}": '
            f'["{role}"]}}.'
            for setting, role in (
                ("ADMIN_ROLE_NAME", "admin"),
                ("USERMANAGER_ROLE_NAME", "user_manager"),
            )
            if setting in self.model_fields_set
        ]

    @model_validator(mode="after")
    def validate_access_management_mode(self: Self):
        has_mapping = self.any_oidc_mapping_is_configured()
        if self.ACCESS_MANAGEMENT_MODE == "ui" and has_mapping:
            raise ValueError(
                "ACCESS_MANAGEMENT_MODE is 'ui', but the OIDC provider(s) "
                f"{self._quoted_providers_with_a_mapping()} map groups to rights "
                "(ROLE_MAPPING or STUDY_PERMISSION_MAPPING). Set ACCESS_MANAGEMENT_MODE to "
                "'mixed' or 'idp', or remove the mappings."
            )
        if self.ACCESS_MANAGEMENT_MODE == "idp" and not has_mapping:
            # idp mode refuses every manual grant except emergency grants that run out, so
            # without a mapping nobody could get lasting rights.
            raise ValueError(
                "ACCESS_MANAGEMENT_MODE is 'idp', but no OIDC provider maps groups to rights "
                "(ROLE_MAPPING or STUDY_PERMISSION_MAPPING). In idp mode MedLog refuses manual "
                "grants except time limited emergency grants, so nobody could get lasting "
                "rights. Add a mapping to an OIDC provider in AUTH_OIDC_PROVIDERS, or set "
                "ACCESS_MANAGEMENT_MODE to 'mixed' or 'ui' to manage rights in MedLog."
            )
        return self

    def get_oidc_managed_study_roles(
        self, study_key: Optional[str], study_display_name: Optional[str]
    ) -> List[str]:
        """Study role keys the OIDC sync manages on this study, over all providers.

        Read from the translated STUDY_PERMISSION_MAPPING the sync applies, so the study key
        and role keys count as well as the old display name and flags. Sorted for a stable API
        response; an empty list means no mapping references the study.
        """
        managed: set[str] = set()
        for provider in self.AUTH_OIDC_PROVIDERS or []:
            managed.update(
                self.get_oidc_provider_mapping(provider).list_roles_mapped_to_study(
                    study_key, study_display_name
                )
            )
        return sorted(managed)

    # Available modules live in MedLog/backend/medlogserver/model/drug_data/importers/__init__.py
    DRUG_IMPORTER_PLUGIN: Literal["MMIPharmindex1_32", "DummyDrugImporterV1"] = Field(
        default="DummyDrugImporterV1",
        description=(
            "Selects the drug data importer plugin. "
            "'DummyDrugImporterV1' uses a small built-in sample dataset, suitable for development and demos. "
            "'MMIPharmindex1_32' imports from the MMI Pharmindex format (version 1.32), "
            "used with German GKV Arzneimittelverzeichnis data. "
            "Choose it before the first start: switching the plugin on a database that already holds drug data "
            "is not supported. MedLog refuses to start in that case. Set it back to the previous value, "
            "or wipe the database (this deletes all MedLog data)."
        ),
        examples=["DummyDrugImporterV1", "MMIPharmindex1_32"],
    )
    DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB: bool = Field(
        default=False,
        description=(
            "If True and the selected DRUG_IMPORTER_PLUGIN supports it, the drug database is updated "
            "automatically in the background when a newer version is detected on the remote source. "
            "The background worker checks for a new version at its start and then every 24 hours, or, when "
            "DRUG_DATA_IMPORT_ALLOWED_HOURS is set, only at the start of each of those hours. "
            "If False, updates must be triggered manually via the REST API or web client."
        ),
    )
    DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB: bool = Field(
        default=False,
        description=(
            "If True and the selected DRUG_IMPORTER_PLUGIN supports it, the REST API endpoint "
            "PUT /drug/db/update is enabled, allowing administrators to trigger a drug data update on demand. "
            "Has no effect if the plugin does not support manual updates."
        ),
    )

    DRUG_IMPORTER_BATCH_SIZE: int = Field(
        default=200000,
        description=(
            "Number of drug records processed per batch during a drug data import. "
            "Larger batches are faster but consume more memory. "
            "Reduce this value on low-memory systems to avoid out-of-memory errors during import."
        ),
        examples=[50000, 100000, 200000],
    )

    DRUG_IMPORTER_SOURCE_FTP_HOST: Optional[str] = Field(
        default=None,
        description=(
            "FTP hostname for the MMIPharmindex1_32 auto-update source. "
            "Only required when DRUG_IMPORTER_PLUGIN='MMIPharmindex1_32' and DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=True."
        ),
        examples=["ftp.mmi-pharmindex.de"],
    )
    DRUG_IMPORTER_SOURCE_FTP_PORT: int = Field(
        default=21,
        description=(
            "FTP port for the MMIPharmindex1_32 update source. "
            "Only required when DRUG_IMPORTER_SOURCE_FTP_HOST is set. "
            "Defaults to the standard FTP port 21."
        ),
        examples=[21],
    )
    DRUG_IMPORTER_SOURCE_FTP_USER: Optional[str] = Field(
        default=None,
        description=(
            "FTP username to authenticate against the MMI Pharmindex FTP server. "
            "Only required when DRUG_IMPORTER_PLUGIN='MMIPharmindex1_32' and DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=True."
        ),
    )
    DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC: int = Field(
        default=3600,
        description=(
            "Minimum time in seconds between consecutive checks of the remote drug data source for a newer version. "
            "Within the cooldown window, MedLog returns a cached result instead of querying the remote. "
            "Increase this to reduce FTP traffic; decrease it to detect updates more quickly."
        ),
        examples=[3600, 86400],
    )

    DRUG_IMPORTER_SOURCE_FTP_PASSWORD: Optional[SecretStr] = Field(
        default=None,
        description=(
            "FTP password to authenticate against the MMI Pharmindex FTP server. "
            "Only required when DRUG_IMPORTER_PLUGIN='MMIPharmindex1_32' and DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=True."
        ),
    )
    DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR: str = Field(
        default="/tmp/medlog_drugdata",
        description=(
            "Local directory where downloaded drug data archives are stored before and during import. "
            "The directory must be writable by the MedLog process. "
            "Use a persistent path (not /tmp) to avoid re-downloading data on every restart. "
            "MedLog deletes old downloaded releases in this directory (see DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS), "
            "so every MedLog instance needs a directory of its own."
        ),
        examples=["/tmp/medlog_drugdata", "/var/lib/medlog/drugdata"],
    )
    DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS: Optional[int] = Field(
        default=2,
        ge=0,
        description=(
            "Number of downloaded drug data releases (the archive and its unpacked directory) kept in "
            "DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR. Before and after each download and after each successful "
            "import, MedLog deletes older releases and keeps the newest ones. Releases that wait for their import, "
            "are being imported or wait for a retry of a failed import are never deleted, and neither are "
            "DRUG_TABLE_PROVISIONING_SOURCE_DIR and files in the directory that MedLog did not download. "
            "Set to null to keep all downloads."
        ),
        examples=[2, 3],
    )

    DRUG_SEARCHENGINE_CLASS: Literal["GenericSQLDrugSearch"] = Field(
        description=(
            "Selects the search engine backend used to answer drug search requests. "
            "Currently only 'GenericSQLDrugSearch' is available, which uses SQL-based full-text search. "
            "This field exists as an extension point for future alternative search backends."
        ),
        default="GenericSQLDrugSearch",
    )
    DRUG_TABLE_PROVISIONING_SOURCE_DIR: Optional[str] = Field(
        description=(
            "Path to a directory containing a pre-built drug dataset in the expected import format. "
            "If MedLog starts with an empty drug database, it will automatically import from this directory. "
            "Useful for offline deployments or pre-seeding a fresh database without a remote FTP source. "
            "An empty value means no directory: MedLog then gets its first dataset from the update source of "
            "DRUG_IMPORTER_PLUGIN."
        ),
        default=str(
            Path(
                Path(__file__).parent.parent, "provisioning_data/dummy_drugset/20241126"
            ).absolute()
        ),
        examples=["/opt/medlog/drugdata/20241126", "/data/gkv_arzneimittel/latest"],
    )

    DRUG_DATA_IMPORT_MAX_ROWS: Optional[int] = Field(
        description=(
            "Limit the number of drug entries imported in a single run. "
            "Useful for debugging or demos where a full import would take too long. "
            "Set to None (default) to import all available entries."
        ),
        default=None,
        examples=[1000, 50000],
    )
    DRUG_DATA_IMPORT_ALLOWED_HOURS: Optional[List[int]] = Field(
        description=(
            "Hours of the day (UTC, 0 to 23) in which the automatic drug data update may run: the check for a "
            "new release, its download and its import. When set, the background worker no longer checks at its "
            "start but at the start of each listed hour, and an import that is still waiting only starts within "
            "these hours. This keeps long, memory intensive imports out of working hours and lets instances that "
            "share a VM use different windows. E.g. [2, 3, 4, 5] allows updates between 02:00 and 06:00 UTC, and "
            "[22, 23, 0, 1] is a window across midnight. "
            "The hours are UTC all year, so in local time the window moves by one hour with daylight saving "
            "time (02:00 UTC is 03:00 in Germany in winter and 04:00 in summer). "
            "List at least two hours, so that the download and the import fit into one window. "
            "Updates started by an administrator (PUT /drug/db/update), the first import of an instance "
            "without drug data and a rebuild of the drug search index start right away. "
            "Null/unset: the background worker checks at its start and then every 24 hours, and imports start "
            "at any time. An empty list or hours outside 0 to 23 stop MedLog at its start."
        ),
        default=None,
        examples=[[2, 3, 4, 5], [22, 23, 0, 1]],
    )
    DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS: int = Field(
        default=3,
        ge=1,
        description=(
            "How often MedLog tries to import the same drug data release. An import that fails or is "
            "interrupted (for example by a restart of the background worker) is cleaned up and tried again "
            "at the next start of the background worker or the next automatic update run, until this number "
            "of attempts is reached. After that the release is skipped until a newer release is published "
            "or an administrator starts the update by hand."
        ),
        examples=[3, 5],
    )

    EXPORT_CACHE_DIR: str = Field(
        default="./export_cache",
        description=(
            "Directory where completed export jobs store their output files (CSV, JSON, etc.). "
            "The directory is created automatically if it does not exist. "
            "Use an absolute path in production to avoid ambiguity."
        ),
        examples=["./export_cache", "/var/lib/medlog/exports"],
    )

    EVENT_TYPES: List[str] = Field(
        default_factory=list,
        description=(
            "List of event types an interview can be recorded as, e.g. an on-site visit or a remote interview. "
            "Study admins configure per event whether the type is fixed, pre-filled (default) or must be chosen "
            "by the interviewer. The type of each interview is part of the study export. "
            "Leave empty to switch the feature off. "
            "Removing a type later does not change interviews that already have it, but it can no longer be selected. "
            "Pass as a JSON array string when setting via environment variable."
        ),
        examples=[["on-site visit", "remote interview"]],
    )

    @field_validator("DRUG_DATA_IMPORT_ALLOWED_HOURS")
    @classmethod
    def validate_drug_data_import_allowed_hours(
        cls, value: Optional[List[int]]
    ) -> Optional[List[int]]:
        if value is None:
            return None
        if not value:
            raise ValueError(
                "DRUG_DATA_IMPORT_ALLOWED_HOURS must not be an empty list, which would never allow an update. "
                "Leave it unset to allow drug data updates at any hour, or list the allowed hours (UTC), "
                "e.g. [2, 3, 4, 5]."
            )
        invalid = [hour for hour in value if not 0 <= hour <= 23]
        if invalid:
            raise ValueError(
                f"DRUG_DATA_IMPORT_ALLOWED_HOURS must only contain hours from 0 to 23 (UTC), got {invalid}. "
                "Midnight is 0, e.g. [22, 23, 0, 1] for a window from 22:00 to 02:00 UTC."
            )
        return sorted(set(value))

    def drug_data_import_allowed_at(
        self, moment: Optional[datetime.datetime] = None
    ) -> bool:
        """True if DRUG_DATA_IMPORT_ALLOWED_HOURS allows a drug data update at `moment`.

        `moment` defaults to now. A naive datetime is taken as UTC, an aware one is
        converted to UTC. Always True when no hours are configured.
        """
        if self.DRUG_DATA_IMPORT_ALLOWED_HOURS is None:
            return True
        if moment is None:
            moment = datetime.datetime.now(datetime.timezone.utc)
        elif moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        return (
            moment.astimezone(datetime.timezone.utc).hour
            in self.DRUG_DATA_IMPORT_ALLOWED_HOURS
        )

    @field_validator("DRUG_TABLE_PROVISIONING_SOURCE_DIR", mode="before")
    @classmethod
    def empty_provisioning_source_dir_means_none(cls, value):
        # An environment variable can not be unset to null, an empty one is the way
        # to say "no directory". Treated as a path, "" is the working directory, and
        # every start would queue a drug data load job for it.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS", mode="before")
    @classmethod
    def parse_keep_downloaded_datasets_null(cls, value):
        # An environment variable is a string, and pydantic-settings does not parse
        # `null` for a plain optional number. Without this the documented value
        # that keeps all downloads would stop MedLog at its start.
        if isinstance(value, str) and value.strip().lower() in ("null", "none"):
            return None
        return value

    @field_validator("EVENT_TYPES")
    @classmethod
    def validate_event_types(cls, value: List[str]) -> List[str]:
        stripped = [event_type.strip() for event_type in value]
        if any(not event_type for event_type in stripped):
            raise ValueError("EVENT_TYPES must not contain empty values.")
        if any(len(event_type) > 64 for event_type in stripped):
            raise ValueError("EVENT_TYPES values must not be longer than 64 characters.")
        if len(set(stripped)) != len(stripped):
            raise ValueError(f"EVENT_TYPES must not contain duplicates: {stripped}")
        return stripped

    INTERVIEW_SELF_DELETE_WINDOW_HOURS: int = Field(
        default=168,
        ge=0,
        le=876000,  # 100 years. Larger values overflow the datetime arithmetic.
        description=(
            "Number of hours an interviewer can delete an interview they created themselves. "
            "The default of 168 hours is 7 days. "
            "The hours are counted from when the interview was entered into MedLog, not from the interview date. "
            "Only interviews without intakes can be deleted this way. "
            "After the window, only a study admin can delete the interview. "
            "Set to 0 to allow only study admins to delete interviews."
        ),
        examples=[168, 24, 2, 0],
    )

    # Removed in favor of the per-study 'proband_external_id_normalization' setting
    # (see medlogserver.model.study.ProbandExternalIdNormalization). The former global
    # PROBAND_IDS_CASE_SENSETIVE value is migrated onto existing studies by the Alembic
    # migration that introduces the per-study columns.

    class SystemAnnouncement(BaseSettings):
        public: bool = Field(
            default=False,
            description="If True, this announcement is also shown to unauthenticated (not logged-in) users.",
        )
        type: Literal["info", "warning", "alert"] = Field(
            default="info",
            description="Visual style of the announcement banner: 'info' is neutral, 'warning' is yellow, 'alert' is red.",
        )
        message: str = Field(
            description="Text content of the announcement displayed in the web client.",
            examples=["Scheduled maintenance on 2025-01-15 from 02:00 to 04:00 UTC."],
        )

    SYSTEM_ANNOUNCEMENTS: List[SystemAnnouncement] = Field(
        default_factory=list,
        description=(
            "List of system-wide announcement banners displayed in the web client. "
            "Public announcements are shown to all visitors; non-public ones only to logged-in users. "
            "Pass as a JSON array string when setting via environment variable."
        ),
        examples=[
            """'[{"type": "info", "public": true, "message": "This is a public message"},{"type": "alert", "public": false, "message": "This is a non-public alert"}]'"""
        ],
    )

    ###### CONFIG END ######
    # "class Config:" is a pydantic-settings pre-defined config class to control the behaviour of our settings model
    # you could call it a "meta config" class
    # if you dont know what this is you can ignore it.
    # https://docs.pydantic.dev/latest/api/base_model/#pydantic.main.BaseModel.model_config

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> Tuple[PydanticBaseSettingsSource, ...]:
        # Resolved per instantiation (unlike env_file, which is fixed at import) so the
        # directory check runs against the environment the app actually starts in.
        if file_secret_settings.secrets_dir is None:
            file_secret_settings.secrets_dir = resolve_secrets_dir()
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    class Config:
        env_nested_delimiter = "__"
        env_file = env_file_path
        env_file_encoding = "utf-8"
        extra = "ignore"
