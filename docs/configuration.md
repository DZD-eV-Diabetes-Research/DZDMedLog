# Configuration Reference

> [!NOTE]
> This file is auto-generated from [`MedLog/backend/medlogserver/config.py`](../MedLog/backend/medlogserver/config.py).
> Run `./build_config_docs.sh` from the repo root to regenerate it.

All settings are supplied via **environment variables**, a `.env` file placed at
`MedLog/backend/medlogserver/.env`, or **secret files** (e.g. Docker secrets).
List settings such as `AUTH_OIDC_PROVIDERS` are passed as one JSON value.

A secret file is named like the setting and holds its value (surrounding whitespace is
stripped), e.g. `/run/secrets/SERVER_SESSION_SECRET`. MedLog reads secret files from
`/run/secrets`, or from the directory set in `MEDLOG_SECRETS_DIR`. Environment variables
and the `.env` file take precedence over secret files. A single OIDC provider value can
be kept out of the `AUTH_OIDC_PROVIDERS` JSON with a secret file named
`AUTH_OIDC_PROVIDERS__<list index>__<SETTING>`, e.g. `AUTH_OIDC_PROVIDERS__0__CLIENT_SECRET`.
A value present in the JSON takes precedence. See
[Production → Secrets](production.md#secrets-docker-secrets) for an example.

---

## `APP_NAME`

Display name of the application. Used in log output, session cookie names, and health-check responses.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"DZDMedLog"` |
| Environment variable | `APP_NAME` |

**Examples:**

*Example 1:*

```yaml
APP_NAME: DZDMedLog
```

*Example 2:*

```yaml
APP_NAME: MyMedLog
```

---

## `DOCKER_MODE`

Set to True when running inside Docker. Adjusts internal path resolution for provisioning files to use the Docker base directory defined by the MEDLOG_DOCKER_BASEDIR environment variable (default: /opt/medlog). The official Dockerfile sets this automatically via ENV DOCKER_MODE=1.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `DOCKER_MODE` |

---

## `FRONTEND_FILES_DIR`

Path to the built Nuxt frontend output directory that contains index.html and all static assets. This directory is served by the backend as the web client. In development, run `npm run build` inside the frontend directory to generate it.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"MedLog/frontend/.output/public"` |
| Environment variable | `FRONTEND_FILES_DIR` |

**Examples:**

*Example 1:*

```yaml
FRONTEND_FILES_DIR: /opt/medlog/frontend/.output/public
```

*Example 2:*

```yaml
FRONTEND_FILES_DIR: ./frontend/.output/public
```

---

## `LOG_LEVEL`

Verbosity of the application logger. DEBUG produces the most output; CRITICAL the least.

| Property | Value |
|---|---|
| Type | Enum |
| Required | No |
| Default | `"INFO"` |
| Allowed values | `CRITICAL` · `ERROR` · `WARNING` · `INFO` · `DEBUG` |
| Environment variable | `LOG_LEVEL` |

---

## `LOG_DISABLE_COLORS`

If True, log output will have no ANSI color coding. Useful for log aggregators or terminals that do not support color escape codes.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `LOG_DISABLE_COLORS` |

---

## `DEMO_MODE`

If True, the application starts in demonstration mode: the database is seeded with sample data, and mandatory secrets such as SERVER_SESSION_SECRET are auto-generated if not provided. Do not use in production.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `DEMO_MODE` |

---

## `DEBUG_SQL`

If True, the SQLAlchemy engine echoes all generated SQL statements to the log. Useful for debugging database queries.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `DEBUG_SQL` |

---

## `SERVER_UVICORN_LOG_LEVEL`

Log level for the Uvicorn ASGI server. Accepts the same values as LOG_LEVEL. If not set, falls back to the value of LOG_LEVEL.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `SERVER_UVICORN_LOG_LEVEL` |

---

## `SERVER_LISTENING_PORT`

TCP port the Uvicorn server binds to and listens on.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `8888` |
| Environment variable | `SERVER_LISTENING_PORT` |

**Examples:**

*Example 1:*

```yaml
SERVER_LISTENING_PORT: 8888
```

*Example 2:*

```yaml
SERVER_LISTENING_PORT: 8080
```

*Example 3:*

```yaml
SERVER_LISTENING_PORT: 80
```

*Example 4:*

```yaml
SERVER_LISTENING_PORT: 443
```

---

## `SERVER_LISTENING_HOST`

Network interface the Uvicorn server binds to. Use '0.0.0.0' to accept connections on all interfaces (required in Docker). Use 'localhost' or '127.0.0.1' to restrict to the local machine only.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"localhost"` |
| Environment variable | `SERVER_LISTENING_HOST` |

**Examples:**

*Example 1:*

```yaml
SERVER_LISTENING_HOST: 0.0.0.0
```

*Example 2:*

```yaml
SERVER_LISTENING_HOST: localhost
```

*Example 3:*

```yaml
SERVER_LISTENING_HOST: 127.0.0.1
```

*Example 4:*

```yaml
SERVER_LISTENING_HOST: 176.16.8.123
```

---

## `PUBLIC_URL`

The URL under which the application is reachable from the outside, including the scheme and any non-default port. This is the single source of truth for every generated absolute URL: the OIDC redirect URI, the post-logout redirect URI and the login endpoints handed to the web client. Set it to your public address when a reverse proxy terminates TLS in front of the app - the app only ever sees the plaintext hop from the proxy and cannot detect the external scheme or hostname on its own. It is unrelated to SERVER_LISTENING_HOST and SERVER_LISTENING_PORT, which only say where the process binds its socket. If left unset it is derived from the deprecated SERVER_PROTOCOL, SERVER_HOSTNAME and SERVER_LISTENING_PORT settings.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `PUBLIC_URL` |

**Examples:**

*Example 1:*

```yaml
PUBLIC_URL: https://medlog.example.com
```

*Example 2:*

```yaml
PUBLIC_URL: http://localhost:8888
```

*Example 3:*

```yaml
PUBLIC_URL: https://medlog.example.com:8443
```

---

## `SERVER_HOSTNAME`

DEPRECATED - use PUBLIC_URL instead. External hostname or domain name under which the API is publicly reachable. Still honoured when PUBLIC_URL is unset, and ignored when it is set. Falls back to 'localhost' when neither is configured.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `SERVER_HOSTNAME` |

**Examples:**

*Example 1:*

```yaml
SERVER_HOSTNAME: medlog.example.com
```

*Example 2:*

```yaml
SERVER_HOSTNAME: localhost
```

*Example 3:*

```yaml
SERVER_HOSTNAME: 10.0.0.5
```

---

## `SERVER_PROTOCOL`

DEPRECATED - use PUBLIC_URL instead. Protocol used to reach the server from the outside. Still honoured when PUBLIC_URL is unset, and ignored when it is set.

| Property | Value |
|---|---|
| Type | Enum |
| Required | No |
| Default | `"http"` |
| Allowed values | `http` · `https` |
| Environment variable | `SERVER_PROTOCOL` |

**Examples:**

*Example 1:*

```yaml
SERVER_PROTOCOL: http
```

*Example 2:*

```yaml
SERVER_PROTOCOL: https
```

---

## `SERVER_TRUSTED_PROXIES`

Peer addresses whose 'X-Forwarded-Proto', 'X-Forwarded-Host' and 'X-Forwarded-For' headers are honoured when building externally visible URLs such as the OIDC redirect URI. Accepts single addresses and CIDR networks. Set this to the address of your reverse proxy - in Docker that is the proxy container's address on the shared network, not '127.0.0.1'. The wildcard '*' trusts every peer and must not be used in production, because then any client can dictate the host and scheme of generated URLs. Note that PUBLIC_URL already fixes the scheme and hostname without trusting anyone; this setting additionally corrects the client IP recorded on user sessions, and lets a proxy serve the app under more than one hostname.

| Property | Value |
|---|---|
| Type | List of str |
| Required | No |
| Default | `["127.0.0.1", "::1"]` |
| Environment variable | `SERVER_TRUSTED_PROXIES` |

**Examples:**

*Example 1:*

```yaml
SERVER_TRUSTED_PROXIES:
- 127.0.0.1
- ::1
```

*Example 2:*

```yaml
SERVER_TRUSTED_PROXIES:
- 10.33.0.200
```

*Example 3:*

```yaml
SERVER_TRUSTED_PROXIES:
- 10.33.0.0/24
```

---

## `SERVER_SESSION_SECRET`

Secret key used to sign and encrypt browser session cookies. Must be at least 64 characters long. Use a cryptographically random string and keep it private — rotating this value invalidates all active sessions.

| Property | Value |
|---|---|
| Type | Object |
| Required | **Yes** |
| Constraints | MinLen(min_length=64) |
| Environment variable | `SERVER_SESSION_SECRET` |

---

## `SET_SESSION_COOKIE_SECURE`

If True, session cookies are only sent over HTTPS (the Secure flag is set). Set to False for local development over plain HTTP, but never in production.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `true` |
| Environment variable | `SET_SESSION_COOKIE_SECURE` |

---

## `CLIENT_URL`

URL where the web client is hosted. Usually the client is bundled with the server and this can be left unset — it is then derived automatically from PUBLIC_URL.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `CLIENT_URL` |

**Examples:**

*Example 1:*

```yaml
CLIENT_URL: https://medlog.example.com
```

*Example 2:*

```yaml
CLIENT_URL: http://localhost:8888
```

---

## `BRANDING_SUPPORT_EMAIL_ADDRESS`

Support email address displayed in the web client's help text. Leave unset to hide the support contact from the UI.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `BRANDING_SUPPORT_EMAIL_ADDRESS` |

**Examples:**

```yaml
BRANDING_SUPPORT_EMAIL_ADDRESS: support@example.com
```

---

## `ACCESS_MANAGEMENT_MODE`

Where rights are managed. `ui`: only in MedLog; a ROLE_MAPPING or STUDY_PERMISSION_MAPPING of an OIDC provider is then a startup error. `mixed`: rights from the identity provider's groups and rights given in MedLog side by side. `idp`: the identity provider manages rights; MedLog refuses manual grants except a time limited emergency grant by an administrator (see ACCESS_BREAK_GLASS_MAX_DAYS). `idp` needs a ROLE_MAPPING or STUDY_PERMISSION_MAPPING on at least one OIDC provider and is a startup error without one, because nobody could then get lasting rights; use `mixed` or `ui` instead. Unset: `mixed` when any OIDC provider has a mapping, else `ui`. The groups named by ADMIN_ROLE_NAME and USERMANAGER_ROLE_NAME give their role in every mode.

| Property | Value |
|---|---|
| Type | Enum |
| Required | No |
| Default | `null` |
| Allowed values | `ui` · `mixed` · `idp` |
| Environment variable | `ACCESS_MANAGEMENT_MODE` |

**Examples:**

*Example 1:*

```yaml
ACCESS_MANAGEMENT_MODE: mixed
```

*Example 2:*

```yaml
ACCESS_MANAGEMENT_MODE: idp
```

---

## `ACCESS_BREAK_GLASS_MAX_DAYS`

In ACCESS_MANAGEMENT_MODE `idp`: the longest an emergency grant of an administrator (through the API or the command `python ./main.py access grant` inside the container) may run, in days. The command needs `--expires` with the end of the grant in this mode, also when it reactivates an account with `--reactivate`.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `7` |
| Constraints | Ge(ge=1), Le(le=30) |
| Environment variable | `ACCESS_BREAK_GLASS_MAX_DAYS` |

**Examples:**

```yaml
ACCESS_BREAK_GLASS_MAX_DAYS: 7
```

---

## `DISABLE_UI_PERMISSION_MANAGEMENT`

Deprecated, use ACCESS_MANAGEMENT_MODE. `true` means `idp` when any OIDC provider has a ROLE_MAPPING or STUDY_PERMISSION_MAPPING, else `mixed`, because `idp` without a mapping would leave nobody able to get lasting rights. `false` means `mixed` when any OIDC provider has a mapping, else `ui`. Ignored when ACCESS_MANAGEMENT_MODE is set. Unlike before, `true` translated to `idp` no longer only hides the controls in the web client: the API also refuses manual grants, except emergency grants. Use ACCESS_MANAGEMENT_MODE `mixed` to keep accepting manual grants through the API.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `null` |
| Environment variable | `DISABLE_UI_PERMISSION_MANAGEMENT` |

**Examples:**

```yaml
DISABLE_UI_PERMISSION_MANAGEMENT: true
```

---

## `SQL_DATABASE_URL`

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

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"sqlite+aiosqlite:///./../../../medlog.sqlite"` |
| Environment variable | `SQL_DATABASE_URL` |

**Examples:**

*Example 1:*

```yaml
SQL_DATABASE_URL: sqlite+aiosqlite:///local.db
```

*Example 2:*

```yaml
SQL_DATABASE_URL: sqlite+aiosqlite:////opt/data.db
```

*Example 3:*

```yaml
SQL_DATABASE_URL: 'sqlite+aiosqlite:///:memory:'
```

*Example 4:*

```yaml
SQL_DATABASE_URL: sqlite+aiosqlite:///./local2.sqlite
```

*Example 5:*

```yaml
SQL_DATABASE_URL: postgresql+psycopg://user:pass@localhost:5432/mydb
```

---

## `ADMIN_USER_NAME`

User name of the built-in local administrator account. Must be between 3 and 128 characters. At every start the account is created if it is missing and holds the `admin` role from the configuration, which can not be revoked and does not depend on any role mapping. While the account is deactivated it has no rights; startup does not reactivate it, the command `python ./main.py access grant --user NAME --role admin --reason '...' --reactivate` inside the container does (in ACCESS_MANAGEMENT_MODE `idp` with `--expires`, see ACCESS_BREAK_GLASS_MAX_DAYS). An OIDC login that results in this user name is refused, so an account of the same name at the identity provider can not log into it. After a change of this setting the previous account keeps its login and other grants, but loses the `admin` role from the configuration.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"admin"` |
| Constraints | StringConstraints(strip_whitespace=True, to_upper=None, to_lower=None, strict=None, min_length=3, max_length=128, pattern=None, ascii_only=None) |
| Environment variable | `ADMIN_USER_NAME` |

**Examples:**

*Example 1:*

```yaml
ADMIN_USER_NAME: admin
```

*Example 2:*

```yaml
ADMIN_USER_NAME: medlog-admin
```

---

## `ADMIN_USER_PW`

Password for the built-in administrator account. Required unless DEMO_MODE is True (which sets it to 'adminadmin'). Choose a strong password for any non-demo deployment.

| Property | Value |
|---|---|
| Type | Object |
| Required | **Yes** |
| Environment variable | `ADMIN_USER_PW` |

---

## `ADMIN_USER_EMAIL`

Email address for the built-in administrator account. Optional.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `ADMIN_USER_EMAIL` |

**Examples:**

```yaml
ADMIN_USER_EMAIL: admin@example.com
```

---

## `ADMIN_ROLE_NAME`

Deprecated. Name of the OIDC group that gives the `admin` role at every login, in every ACCESS_MANAGEMENT_MODE, and the old role name that the upgrade translated into the `admin` role. Prefer an explicit ROLE_MAPPING entry such as `{"my-admins": ["admin"]}`. Setting it explicitly gives a deprecation warning. When upgrading: keep the old value unchanged until the first start of the new version has migrated the rights, because the migration reads it to decide which stored roles were admin roles; move to role keys in ROLE_MAPPING only afterwards.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"medlog-admin"` |
| Environment variable | `ADMIN_ROLE_NAME` |

**Examples:**

*Example 1:*

```yaml
ADMIN_ROLE_NAME: medlog-admin
```

*Example 2:*

```yaml
ADMIN_ROLE_NAME: app-admin
```

---

## `USERMANAGER_ROLE_NAME`

Deprecated. Name of the OIDC group that gives the `user_manager` role at every login, in every ACCESS_MANAGEMENT_MODE, and the old role name that the upgrade translated into the `user_manager` role. Prefer an explicit ROLE_MAPPING entry such as `{"my-user-managers": ["user_manager"]}`. Setting it explicitly gives a deprecation warning. When upgrading: keep the old value unchanged until the first start of the new version has migrated the rights, because the migration reads it to decide which stored roles were user manager roles; move to role keys in ROLE_MAPPING only afterwards.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"medlog-user-manager"` |
| Environment variable | `USERMANAGER_ROLE_NAME` |

**Examples:**

*Example 1:*

```yaml
USERMANAGER_ROLE_NAME: medlog-user-manager
```

*Example 2:*

```yaml
USERMANAGER_ROLE_NAME: user-admin
```

---

## `BACKGROUND_WORKER_START_IN_EXTRA_PROCESS`

If True, the background worker (responsible for drug data imports, provisioning, etc.) is launched automatically alongside the web server in a separate OS process. If False, the worker is not started — you must run a second instance manually using the dedicated worker entry point.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `true` |
| Environment variable | `BACKGROUND_WORKER_START_IN_EXTRA_PROCESS` |

---

## `BACKGROUND_WORKER_TIDY_UP_FINISHED_JOBS_AFTER_N_MIN`

How many minutes to keep completed background job records in the database before deleting them. Keeping records for a while is useful for debugging. Set to None to retain finished job records indefinitely.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `1440` |
| Environment variable | `BACKGROUND_WORKER_TIDY_UP_FINISHED_JOBS_AFTER_N_MIN` |

---

## `APP_PROVISIONING_DATA_YAML_FILES`

List of absolute paths to YAML files whose content is deserialized into MedLog models and loaded into the database on startup. Use this to pre-populate studies, users, or other entities in a fresh deployment. At every start each entry is created if it is missing and left alone otherwise. Rights are given as entries of `medlogserver.model.access_grant.AccessGrantProvisioning` (`user_id`, `role`, `scope`, and `study_id` for the scope `study`); they get the source `provisioning`. A grant revoked in MedLog is given again at the next start while it is in the file. The old forms (`roles` on users, `StudyPermisson` entries) and any entry that can not be loaded stop the start with a message. See `provisioning_data/demo_data/single_study_demo_data.yaml` for an example. In DEMO_MODE a sample dataset is added automatically.

| Property | Value |
|---|---|
| Type | List of str |
| Required | No |
| Environment variable | `APP_PROVISIONING_DATA_YAML_FILES` |

**Examples:**

*Example 1:*

```yaml
APP_PROVISIONING_DATA_YAML_FILES:
- /opt/medlog/provisioning/my_study.yaml
```

*Example 2:*

```yaml
APP_PROVISIONING_DATA_YAML_FILES:
- ./provisioning_data/demo_data/single_study_demo_data.yaml
```

---

## `APP_PROVISIONING_DEFAULT_DATA_YAML_FILE`

Path to the built-in default data YAML file that is always loaded into the database on startup. It contains baseline background jobs, vocabularies, and system defaults required for the app to function. Under normal circumstances you do not need to change this. To provision custom data such as studies, use APP_PROVISIONING_DATA_YAML_FILES instead.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"MedLog/backend/medlogserver/default_data.yaml"` |
| Environment variable | `APP_PROVISIONING_DEFAULT_DATA_YAML_FILE` |

---

## `APP_STUDY_PERMISSION_SYSTEM_DISABLED_BY_DEFAULT`

If True, all users can access all newly created studies and edit interviews without being explicitly granted permissions. Useful for small, trusted deployments where fine-grained access control is not needed. Has no effect on existing studies — only newly created studies inherit this default.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `APP_STUDY_PERMISSION_SYSTEM_DISABLED_BY_DEFAULT` |

---

## `AUTH_BASIC_LOGIN_IS_ENABLED`

Allow users with locally stored credentials (username + password) to log in. Disable when authentication is handled entirely by an external OIDC provider and you want to prevent direct password-based logins.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `true` |
| Environment variable | `AUTH_BASIC_LOGIN_IS_ENABLED` |

---

## `AUTH_BASIC_USER_DB_REGISTER_ENABLED`

NOT YET IMPLEMENTED. Placeholder for a future self-registration feature. Self-registration of users is currently not supported; this field is locked to False and cannot be enabled.

| Property | Value |
|---|---|
| Type | Enum |
| Required | No |
| Default | `false` |
| Allowed values | `False` |
| Environment variable | `AUTH_BASIC_USER_DB_REGISTER_ENABLED` |

---

## `API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES`

How many minutes an API access token remains valid after it is issued. Applies to tokens created via the token login endpoints (`/api/auth/basic/login/token`). Tokens created in the token management UI use `API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS` and `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS` instead. Set to None for tokens that never expire (not recommended for production).

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `10080` |
| Environment variable | `API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES` |

**Examples:**

*Example 1:*

```yaml
API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES: 60
```

*Example 2:*

```yaml
API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES: 1440
```

*Example 3:*

```yaml
API_TOKEN_DEFAULT_EXPIRY_TIME_MINUTES: 10080
```

---

## `API_TOKEN_MANAGEMENT_ENABLED`

Allow logged-in users to create, list and revoke their own long-lived API tokens (endpoints under `/api/user/me/api-token`), e.g. to use the MedLog API from external scripts. The tokens are bound to the user, not to the login they were created with, so they keep working after a logout and for OIDC users. They stop working when they expire, get revoked (by the user or a user manager) or the user is deactivated. Switching this off again also rejects all tokens created while it was on, until it is switched back on. Tokens can only be managed from a browser session, never with an API token. Does not affect the token login endpoints.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `API_TOKEN_MANAGEMENT_ENABLED` |

---

## `API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS`

Lifetime in days a managed API token gets when the user does not choose one. Must not exceed `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS`. Set to None to create non-expiring tokens by default, which requires `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS` to be None as well.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `30` |
| Constraints | Ge(ge=1), Le(le=3650) |
| Environment variable | `API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS` |

**Examples:**

*Example 1:*

```yaml
API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS: 7
```

*Example 2:*

```yaml
API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS: 30
```

*Example 3:*

```yaml
API_TOKEN_MANAGEMENT_DEFAULT_EXPIRY_DAYS: 90
```

---

## `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS`

The longest lifetime in days a user may choose for a managed API token. Set to None to allow tokens without any expiry date (not recommended for production). Even then a chosen lifetime can not exceed 3650 days.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `365` |
| Constraints | Ge(ge=1), Le(le=3650) |
| Environment variable | `API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS` |

**Examples:**

*Example 1:*

```yaml
API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS: 90
```

*Example 2:*

```yaml
API_TOKEN_MANAGEMENT_MAX_EXPIRY_DAYS: 365
```

---

## `API_TOKEN_MANAGEMENT_MAX_TOKENS_PER_USER`

How many unexpired managed API tokens one user may have at the same time. Tokens from the token login endpoints do not count. Set to None for no limit.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `20` |
| Constraints | Ge(ge=1) |
| Environment variable | `API_TOKEN_MANAGEMENT_MAX_TOKENS_PER_USER` |

**Examples:**

*Example 1:*

```yaml
API_TOKEN_MANAGEMENT_MAX_TOKENS_PER_USER: 5
```

*Example 2:*

```yaml
API_TOKEN_MANAGEMENT_MAX_TOKENS_PER_USER: 20
```

---

## `API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS`

Managed API tokens of a user who logs in via OpenID Connect stop authenticating when the user's last OIDC login is older than this many days. They work again after the next login. Roles and study permissions of OIDC users are only synced from the provider at login, and MedLog does not learn when a user is removed from the provider. Without this limit a token would keep the access the user had at the last login until the token expires. Set to None to disable the check (tokens then keep working until they expire, are revoked or the user is deactivated in MedLog). Users without any OIDC login are not affected.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `30` |
| Constraints | Ge(ge=1) |
| Environment variable | `API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS` |

**Examples:**

*Example 1:*

```yaml
API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS: 7
```

*Example 2:*

```yaml
API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS: 30
```

*Example 3:*

```yaml
API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS: 90
```

---

## `AUTH_OIDC_EXPIRED_LOGIN_RETENTION_MINUTES`

How many minutes an OpenID Connect login is kept after its access token expired. While it is kept, a browser session can still renew the access token with the stored refresh token, so the user stays logged in. After that the background token cleaner deletes the login, its sessions and the API tokens derived from it, and the user has to log in again. Set this to at least the refresh token lifetime of your OIDC provider. `0` deletes a login as soon as its access token expired, so users have to log in again whenever that happens.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `43200` |
| Constraints | Ge(ge=0) |
| Environment variable | `AUTH_OIDC_EXPIRED_LOGIN_RETENTION_MINUTES` |

**Examples:**

*Example 1:*

```yaml
AUTH_OIDC_EXPIRED_LOGIN_RETENTION_MINUTES: 1440
```

*Example 2:*

```yaml
AUTH_OIDC_EXPIRED_LOGIN_RETENTION_MINUTES: 43200
```

---

## `AUTH_MERGE_USERS_FROM_DIFFERENT_PROVIDERS`

NOT YET IMPLEMENTED. Placeholder for a future cross-provider user-merge feature. When implemented: if True, a user authenticating via a different provider but with the same username as an existing account will be merged into that account. If False, a duplicate username from a second provider will raise an error. Currently has no effect.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `true` |
| Environment variable | `AUTH_MERGE_USERS_FROM_DIFFERENT_PROVIDERS` |

---

## `AUTH_OIDC_TOKEN_STORAGE_SECRET`

Secret string used to encrypt OIDC access and refresh tokens before storing them in the database. Required when AUTH_OIDC_PROVIDERS is non-empty — provide a long random string and keep it stable across restarts. Rotating this value invalidates all stored OIDC tokens and forces all OIDC users to re-authenticate. If no OIDC providers are configured, this value is auto-generated (tokens are never stored in that case).

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `AUTH_OIDC_TOKEN_STORAGE_SECRET` |

---

## `AUTH_OIDC_MAX_SESSION_AGE_HOURS`

Browser sessions and login tokens from an OpenID Connect login end this many hours after that login, even while the provider keeps renewing the access token. The user then has to log in again. Unset (the default): such a session lasts as long as the provider renews it. Password logins and managed API tokens are not affected (for the latter see API_TOKEN_MANAGEMENT_OIDC_LOGIN_MAX_AGE_DAYS).

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `null` |
| Constraints | Gt(gt=0) |
| Environment variable | `AUTH_OIDC_MAX_SESSION_AGE_HOURS` |

**Examples:**

*Example 1:*

```yaml
AUTH_OIDC_MAX_SESSION_AGE_HOURS: 8
```

*Example 2:*

```yaml
AUTH_OIDC_MAX_SESSION_AGE_HOURS: 24
```

---

## `AUTH_OIDC_PROVIDERS`

List of OpenID Connect (OIDC) provider configurations for federated authentication. Each entry represents one external identity provider (e.g. Keycloak, Azure AD). Leave empty to use only local username/password login.

| Property | Value |
|---|---|
| Type | List of Object (OpenIDConnectProvider) |
| Required | No |
| Environment variable | `AUTH_OIDC_PROVIDERS` |

---

### `AUTH_OIDC_PROVIDERS[*]` — `OpenIDConnectProvider` schema

---

### `AUTH_OIDC_PROVIDERS[*].ENABLED`

Only adds the origin of the provider's CONFIGURATION_ENDPOINT to the CORS allow list. Login and group sync apply to every provider in AUTH_OIDC_PROVIDERS, whatever this value. Remove a provider from the list to switch it off.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__ENABLED` |

---

### `AUTH_OIDC_PROVIDERS[*].PROVIDER_DISPLAY_NAME`

Display name shown on the login page for this provider. Must be unique across all configured OIDC providers.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"My OpenID Connect Login"` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__PROVIDER_DISPLAY_NAME` |

**Examples:**

*Example 1:*

```yaml
PROVIDER_DISPLAY_NAME: Keycloak
```

*Example 2:*

```yaml
PROVIDER_DISPLAY_NAME: Azure AD
```

*Example 3:*

```yaml
PROVIDER_DISPLAY_NAME: Google
```

---

### `AUTH_OIDC_PROVIDERS[*].AUTO_LOGIN`

If True, the client immediately redirects to this provider's login page instead of showing MedLog's own login form. Only meaningful when exactly one OIDC provider is configured.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__AUTO_LOGIN` |

---

### `AUTH_OIDC_PROVIDERS[*].CONFIGURATION_ENDPOINT`

OpenID Connect discovery document URL of the provider (the 'well-known' endpoint). MedLog fetches the authorization, token, and JWKS endpoints from this URL automatically.

| Property | Value |
|---|---|
| Type | str |
| Required | **Yes** |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__CONFIGURATION_ENDPOINT` |

**Examples:**

*Example 1:*

```yaml
CONFIGURATION_ENDPOINT: https://keycloak.example.com/realms/myrealm/.well-known/openid-configuration
```

*Example 2:*

```yaml
CONFIGURATION_ENDPOINT: https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration
```

---

### `AUTH_OIDC_PROVIDERS[*].CLIENT_ID`

Client ID registered for MedLog in the OIDC provider.

| Property | Value |
|---|---|
| Type | str |
| Required | **Yes** |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__CLIENT_ID` |

**Examples:**

*Example 1:*

```yaml
CLIENT_ID: medlog-client
```

*Example 2:*

```yaml
CLIENT_ID: abc123xyz
```

---

### `AUTH_OIDC_PROVIDERS[*].CLIENT_SECRET`

Client secret registered for MedLog in the OIDC provider. Keep this value private.

| Property | Value |
|---|---|
| Type | Object |
| Required | **Yes** |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__CLIENT_SECRET` |

---

### `AUTH_OIDC_PROVIDERS[*].SCOPES`

OAuth2/OIDC scopes to request from the provider. The 'offline_access' scope requests a refresh token, which keeps the session alive without requiring the user to log in again after the access token expires. Remove it if your provider does not support refresh tokens.

| Property | Value |
|---|---|
| Type | List of str |
| Required | No |
| Default | `["openid", "profile", "email", "offline_access"]` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__SCOPES` |

**Examples:**

```yaml
SCOPES:
- openid
- profile
- email
- offline_access
```

---

### `AUTH_OIDC_PROVIDERS[*].USER_NAME_CLAIM`

Claim in the OIDC ID token that contains the unique, stable username used as the MedLog account identifier. This value must be unique per user and must not change over time. Formerly USER_NAME_ATTRIBUTE, which is still read with a warning.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"preferred_username"` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__USER_NAME_CLAIM` |

**Examples:**

*Example 1:*

```yaml
USER_NAME_CLAIM: preferred_username
```

*Example 2:*

```yaml
USER_NAME_CLAIM: sub
```

*Example 3:*

```yaml
USER_NAME_CLAIM: upn
```

---

### `AUTH_OIDC_PROVIDERS[*].USER_DISPLAY_NAME_CLAIM`

Claim in the OIDC ID token used as the user's display name in the MedLog UI. Note: the default 'display_name' is not a standard OIDC claim; common alternatives are 'name' or 'given_name'. Formerly USER_DISPLAY_NAME_ATTRIBUTE, which is still read with a warning.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"display_name"` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__USER_DISPLAY_NAME_CLAIM` |

**Examples:**

*Example 1:*

```yaml
USER_DISPLAY_NAME_CLAIM: display_name
```

*Example 2:*

```yaml
USER_DISPLAY_NAME_CLAIM: name
```

*Example 3:*

```yaml
USER_DISPLAY_NAME_CLAIM: given_name
```

---

### `AUTH_OIDC_PROVIDERS[*].USER_MAIL_CLAIM`

Claim in the OIDC ID token that contains the user's email address. Formerly USER_MAIL_ATTRIBUTE, which is still read with a warning.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"email"` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__USER_MAIL_CLAIM` |

**Examples:**

```yaml
USER_MAIL_CLAIM: email
```

---

### `AUTH_OIDC_PROVIDERS[*].USER_GROUPS_CLAIM`

Claim in the OIDC ID token or userinfo that contains the list of groups the user belongs to. Used for ROLE_MAPPING and STUDY_PERMISSION_MAPPING. The name varies by provider, common values are 'groups' or 'roles'. Anything but a list of strings counts as a missing claim. Formerly USER_GROUPS_ATTRIBUTE, which is still read with a warning.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"groups"` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__USER_GROUPS_CLAIM` |

**Examples:**

*Example 1:*

```yaml
USER_GROUPS_CLAIM: groups
```

*Example 2:*

```yaml
USER_GROUPS_CLAIM: roles
```

*Example 3:*

```yaml
USER_GROUPS_CLAIM: cognito:groups
```

---

### `AUTH_OIDC_PROVIDERS[*].AUTO_CREATE_AUTHORIZED_USER`

If True, a new MedLog user account is created automatically on the first login via this OIDC provider when no matching local account exists. If False, only users that already have a local account can log in via OIDC. An OIDC login uses the existing account with the same user name. If that account has a password, never logged in via OIDC and was not created in advance for OIDC (`expected_auth_source` `oidc`), the first OIDC login takes it over: its password, its managed API tokens and its manually given roles beyond single studies (scope `instance` and `all_studies`) are removed and recorded in the audit log; its study roles stay. A manual admin role stays if the instance would otherwise have no active administrator. The roles from the provider's groups apply right after.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `true` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__AUTO_CREATE_AUTHORIZED_USER` |

---

### `AUTH_OIDC_PROVIDERS[*].AUTO_CREATE_STUDY_FROM_MAPPING`

If a study referenced in STUDY_PERMISSION_MAPPING does not exist in the database, create it automatically on the first OIDC login that triggers the mapping. Useful when studies are managed entirely via the OIDC configuration. Default is False: missing studies produce a warning and are skipped.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__AUTO_CREATE_STUDY_FROM_MAPPING` |

---

### `AUTH_OIDC_PROVIDERS[*].RESYNC_GROUPS_ON_REFRESH`

Apply ROLE_MAPPING and STUDY_PERMISSION_MAPPING again whenever MedLog renews the access token of a browser session at this provider, not only at login. The groups are read from the ID token of the renewal, or from the userinfo endpoint when it has none. A user removed from a group in the identity provider then loses the rights of that group within one access token lifetime instead of at the next login. A renewal without a usable groups claim changes nothing. Set to false to sync the groups at login only.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `true` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__RESYNC_GROUPS_ON_REFRESH` |

---

### `AUTH_OIDC_PROVIDERS[*].PREFIX_USERNAME_WITH_PROVIDER_SLUG`

If True, the provider's URL-safe slug is prepended to usernames from this provider (e.g. 'keycloak_john.doe'). An account created in advance for a user of this provider needs this prefix in its user name too. Prevents username collisions when multiple OIDC providers are configured and users from different providers could share the same username.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__PREFIX_USERNAME_WITH_PROVIDER_SLUG` |

---

### `AUTH_OIDC_PROVIDERS[*].ROLE_MAPPING`

Maps OIDC groups to MedLog roles. Each key is an OIDC group name; the value is a list of role keys: the instance roles admin, user_manager, study_coordinator, or the study roles viewer, interviewer, exporter, study_admin, which then apply to all studies, including studies created later. The old role names configured in ADMIN_ROLE_NAME and USERMANAGER_ROLE_NAME are still accepted and translated, with a warning at startup. Any other value stops the server at startup. Roles from this mapping are given and taken away at every login of the user (and when the session is renewed), MedLog never changes roles given by hand.

| Property | Value |
|---|---|
| Type | Dictionary of (str, List of str) |
| Required | No |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__ROLE_MAPPING` |

**Examples:**

```yaml
ROLE_MAPPING:
  oidc_appadmins:
  - admin
  oidc_exporters:
  - exporter
```

---

### `AUTH_OIDC_PROVIDERS[*].STUDY_PERMISSION_MAPPING`

Maps OIDC groups to roles on single studies. The top-level key is the study key (shown in the study settings); each inner key is an OIDC group name; the value is a list of study role keys: viewer, interviewer, exporter, study_admin. A study display name as top-level key and the old flags is_study_viewer, is_study_interviewer, is_study_admin are still accepted and translated, with a warning (the flags of one group become the role of the highest flag). Any other value stops the server at startup. When upgrading: keep an old mapping unchanged until the first start of the new version has migrated the rights, because the migration reads it to record which provider may later update or take back the study rights it gave; move to study keys and role keys only afterwards.

| Property | Value |
|---|---|
| Type | Dictionary of (str, Dictionary of (str, List of str)) |
| Required | No |
| Environment variable | `AUTH_OIDC_PROVIDERS[*]__STUDY_PERMISSION_MAPPING` |

**Examples:**

```yaml
STUDY_PERMISSION_MAPPING: "{\n                            \"my-study\": {\n      \
  \                          \"medlog-oidc-group-interviewer\": [\"interviewer\"],\n\
  \                                \"medlog-oidc-group-exporter\": [\"exporter\"],\n\
  \                                \"medlog-oidc-group-admin\": [\"study_admin\"]\n\
  \                            }\n                            }\n"
```

---

## `DRUG_IMPORTER_PLUGIN`

Selects the drug data importer plugin. 'DummyDrugImporterV1' uses a small built-in sample dataset, suitable for development and demos. 'MMIPharmindex1_32' imports from the MMI Pharmindex format (version 1.32), used with German GKV Arzneimittelverzeichnis data. Choose it before the first start: switching the plugin on a database that already holds drug data is not supported. MedLog refuses to start in that case. Set it back to the previous value, or wipe the database (this deletes all MedLog data).

| Property | Value |
|---|---|
| Type | Enum |
| Required | No |
| Default | `"DummyDrugImporterV1"` |
| Allowed values | `MMIPharmindex1_32` · `DummyDrugImporterV1` |
| Environment variable | `DRUG_IMPORTER_PLUGIN` |

**Examples:**

*Example 1:*

```yaml
DRUG_IMPORTER_PLUGIN: DummyDrugImporterV1
```

*Example 2:*

```yaml
DRUG_IMPORTER_PLUGIN: MMIPharmindex1_32
```

---

## `DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB`

If True and the selected DRUG_IMPORTER_PLUGIN supports it, the drug database is updated automatically in the background when a newer version is detected on the remote source. The background worker checks for a new version at its start and then every 24 hours, or, when DRUG_DATA_IMPORT_ALLOWED_HOURS is set, only at the start of each of those hours. If False, updates must be triggered manually via the REST API or web client.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB` |

---

## `DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB`

If True and the selected DRUG_IMPORTER_PLUGIN supports it, the REST API endpoint PUT /drug/db/update is enabled, allowing administrators to trigger a drug data update on demand. Has no effect if the plugin does not support manual updates.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `DRUG_IMPORTER_ALLOW_MANUAL_UPDATE_DRUG_DB` |

---

## `DRUG_IMPORTER_BATCH_SIZE`

Number of drug records processed per batch during a drug data import. Larger batches are faster but consume more memory. Reduce this value on low-memory systems to avoid out-of-memory errors during import.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `200000` |
| Environment variable | `DRUG_IMPORTER_BATCH_SIZE` |

**Examples:**

*Example 1:*

```yaml
DRUG_IMPORTER_BATCH_SIZE: 50000
```

*Example 2:*

```yaml
DRUG_IMPORTER_BATCH_SIZE: 100000
```

*Example 3:*

```yaml
DRUG_IMPORTER_BATCH_SIZE: 200000
```

---

## `DRUG_IMPORTER_SOURCE_FTP_HOST`

FTP hostname for the MMIPharmindex1_32 auto-update source. Only required when DRUG_IMPORTER_PLUGIN='MMIPharmindex1_32' and DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=True.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `DRUG_IMPORTER_SOURCE_FTP_HOST` |

**Examples:**

```yaml
DRUG_IMPORTER_SOURCE_FTP_HOST: ftp.mmi-pharmindex.de
```

---

## `DRUG_IMPORTER_SOURCE_FTP_PORT`

FTP port for the MMIPharmindex1_32 update source. Only required when DRUG_IMPORTER_SOURCE_FTP_HOST is set. Defaults to the standard FTP port 21.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `21` |
| Environment variable | `DRUG_IMPORTER_SOURCE_FTP_PORT` |

**Examples:**

```yaml
DRUG_IMPORTER_SOURCE_FTP_PORT: 21
```

---

## `DRUG_IMPORTER_SOURCE_FTP_USER`

FTP username to authenticate against the MMI Pharmindex FTP server. Only required when DRUG_IMPORTER_PLUGIN='MMIPharmindex1_32' and DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=True.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `null` |
| Environment variable | `DRUG_IMPORTER_SOURCE_FTP_USER` |

---

## `DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC`

Minimum time in seconds between consecutive checks of the remote drug data source for a newer version. Within the cooldown window, MedLog returns a cached result instead of querying the remote. Increase this to reduce FTP traffic; decrease it to detect updates more quickly.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `3600` |
| Environment variable | `DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC` |

**Examples:**

*Example 1:*

```yaml
DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC: 3600
```

*Example 2:*

```yaml
DRUG_IMPORTER_REMOTE_VERSION_CHECK_COOLDOWN_TIME_SEC: 86400
```

---

## `DRUG_IMPORTER_SOURCE_FTP_PASSWORD`

FTP password to authenticate against the MMI Pharmindex FTP server. Only required when DRUG_IMPORTER_PLUGIN='MMIPharmindex1_32' and DRUG_IMPORTER_AUTO_UPDATE_DRUG_DB=True.

| Property | Value |
|---|---|
| Type | Object |
| Required | No |
| Default | `null` |
| Environment variable | `DRUG_IMPORTER_SOURCE_FTP_PASSWORD` |

---

## `DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR`

Local directory where downloaded drug data archives are stored before and during import. The directory must be writable by the MedLog process. Use a persistent path (not /tmp) to avoid re-downloading data on every restart. MedLog deletes old downloaded releases in this directory (see DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS), so every MedLog instance needs a directory of its own.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"/tmp/medlog_drugdata"` |
| Environment variable | `DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR` |

**Examples:**

*Example 1:*

```yaml
DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR: /tmp/medlog_drugdata
```

*Example 2:*

```yaml
DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR: /var/lib/medlog/drugdata
```

---

## `DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS`

Number of downloaded drug data releases (the archive and its unpacked directory) kept in DRUG_IMPORTER_DRUG_DATA_SETS_STORAGE_DIR. Before and after each download and after each successful import, MedLog deletes older releases and keeps the newest ones. Releases that wait for their import, are being imported or wait for a retry of a failed import are never deleted, and neither are DRUG_TABLE_PROVISIONING_SOURCE_DIR and files in the directory that MedLog did not download. Set to null to keep all downloads.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `2` |
| Constraints | Ge(ge=0) |
| Environment variable | `DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS` |

**Examples:**

*Example 1:*

```yaml
DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS: 2
```

*Example 2:*

```yaml
DRUG_IMPORTER_KEEP_DOWNLOADED_DATASETS: 3
```

---

## `DRUG_SEARCHENGINE_CLASS`

Selects the search engine backend used to answer drug search requests. Currently only 'GenericSQLDrugSearch' is available, which uses SQL-based full-text search. This field exists as an extension point for future alternative search backends.

| Property | Value |
|---|---|
| Type | Enum |
| Required | No |
| Default | `"GenericSQLDrugSearch"` |
| Allowed values | `GenericSQLDrugSearch` |
| Environment variable | `DRUG_SEARCHENGINE_CLASS` |

---

## `DRUG_TABLE_PROVISIONING_SOURCE_DIR`

Path to a directory containing a pre-built drug dataset in the expected import format. If MedLog starts with an empty drug database, it will automatically import from this directory. Useful for offline deployments or pre-seeding a fresh database without a remote FTP source. An empty value means no directory: MedLog then gets its first dataset from the update source of DRUG_IMPORTER_PLUGIN.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"MedLog/backend/provisioning_data/dummy_drugset/20241126"` |
| Environment variable | `DRUG_TABLE_PROVISIONING_SOURCE_DIR` |

**Examples:**

*Example 1:*

```yaml
DRUG_TABLE_PROVISIONING_SOURCE_DIR: /opt/medlog/drugdata/20241126
```

*Example 2:*

```yaml
DRUG_TABLE_PROVISIONING_SOURCE_DIR: /data/gkv_arzneimittel/latest
```

---

## `DRUG_DATA_IMPORT_MAX_ROWS`

Limit the number of drug entries imported in a single run. Useful for debugging or demos where a full import would take too long. Set to None (default) to import all available entries.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `null` |
| Environment variable | `DRUG_DATA_IMPORT_MAX_ROWS` |

**Examples:**

*Example 1:*

```yaml
DRUG_DATA_IMPORT_MAX_ROWS: 1000
```

*Example 2:*

```yaml
DRUG_DATA_IMPORT_MAX_ROWS: 50000
```

---

## `DRUG_DATA_IMPORT_ALLOWED_HOURS`

Hours of the day (UTC, 0 to 23) in which the automatic drug data update may run: the check for a new release, its download and its import. When set, the background worker no longer checks at its start but at the start of each listed hour, and an import that is still waiting only starts within these hours. This keeps long, memory intensive imports out of working hours and lets instances that share a VM use different windows. E.g. [2, 3, 4, 5] allows updates between 02:00 and 06:00 UTC, and [22, 23, 0, 1] is a window across midnight. The hours are UTC all year, so in local time the window moves by one hour with daylight saving time (02:00 UTC is 03:00 in Germany in winter and 04:00 in summer). List at least two hours, so that the download and the import fit into one window. Updates started by an administrator (PUT /drug/db/update), the first import of an instance without drug data and a rebuild of the drug search index start right away. Null/unset: the background worker checks at its start and then every 24 hours, and imports start at any time. An empty list or hours outside 0 to 23 stop MedLog at its start.

| Property | Value |
|---|---|
| Type | List of int |
| Required | No |
| Default | `null` |
| Environment variable | `DRUG_DATA_IMPORT_ALLOWED_HOURS` |

**Examples:**

*Example 1:*

```yaml
DRUG_DATA_IMPORT_ALLOWED_HOURS:
- 2
- 3
- 4
- 5
```

*Example 2:*

```yaml
DRUG_DATA_IMPORT_ALLOWED_HOURS:
- 22
- 23
- 0
- 1
```

---

## `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS`

How often MedLog tries to import the same drug data release. An import that fails or is interrupted (for example by a restart of the background worker) is cleaned up and tried again at the next start of the background worker or the next automatic update run, until this number of attempts is reached. After that the release is skipped until a newer release is published or an administrator starts the update by hand.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `3` |
| Constraints | Ge(ge=1) |
| Environment variable | `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS` |

**Examples:**

*Example 1:*

```yaml
DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS: 3
```

*Example 2:*

```yaml
DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS: 5
```

---

## `EXPORT_CACHE_DIR`

Directory where completed export jobs store their output files (CSV, JSON, etc.). The directory is created automatically if it does not exist. Use an absolute path in production to avoid ambiguity.

| Property | Value |
|---|---|
| Type | str |
| Required | No |
| Default | `"./export_cache"` |
| Environment variable | `EXPORT_CACHE_DIR` |

**Examples:**

*Example 1:*

```yaml
EXPORT_CACHE_DIR: ./export_cache
```

*Example 2:*

```yaml
EXPORT_CACHE_DIR: /var/lib/medlog/exports
```

---

## `EVENT_TYPES`

List of event types an interview can be recorded as, e.g. an on-site visit or a remote interview. Study admins configure per event whether the type is fixed, pre-filled (default) or must be chosen by the interviewer. The type of each interview is part of the study export. Leave empty to switch the feature off. Removing a type later does not change interviews that already have it, but it can no longer be selected. Pass as a JSON array string when setting via environment variable.

| Property | Value |
|---|---|
| Type | List of str |
| Required | No |
| Environment variable | `EVENT_TYPES` |

**Examples:**

```yaml
EVENT_TYPES:
- on-site visit
- remote interview
```

---

## `INTERVIEW_SELF_DELETE_WINDOW_HOURS`

Number of hours an interviewer can delete an interview they created themselves. The default of 168 hours is 7 days. The hours are counted from when the interview was entered into MedLog, not from the interview date. Only interviews without intakes can be deleted this way. After the window, only a study admin can delete the interview. Set to 0 to allow only study admins to delete interviews.

| Property | Value |
|---|---|
| Type | int |
| Required | No |
| Default | `168` |
| Constraints | Ge(ge=0), Le(le=876000) |
| Environment variable | `INTERVIEW_SELF_DELETE_WINDOW_HOURS` |

**Examples:**

*Example 1:*

```yaml
INTERVIEW_SELF_DELETE_WINDOW_HOURS: 168
```

*Example 2:*

```yaml
INTERVIEW_SELF_DELETE_WINDOW_HOURS: 24
```

*Example 3:*

```yaml
INTERVIEW_SELF_DELETE_WINDOW_HOURS: 2
```

*Example 4:*

```yaml
INTERVIEW_SELF_DELETE_WINDOW_HOURS: 0
```

---

## `SYSTEM_ANNOUNCEMENTS`

List of system-wide announcement banners displayed in the web client. Public announcements are shown to all visitors; non-public ones only to logged-in users. Pass as a JSON array string when setting via environment variable.

| Property | Value |
|---|---|
| Type | List of Object (SystemAnnouncement) |
| Required | No |
| Environment variable | `SYSTEM_ANNOUNCEMENTS` |

**Examples:**

```yaml
SYSTEM_ANNOUNCEMENTS: '''[{"type": "info", "public": true, "message": "This is a public
  message"},{"type": "alert", "public": false, "message": "This is a non-public alert"}]'''
```

---

### `SYSTEM_ANNOUNCEMENTS[*]` — `SystemAnnouncement` schema

---

### `SYSTEM_ANNOUNCEMENTS[*].public`

If True, this announcement is also shown to unauthenticated (not logged-in) users.

| Property | Value |
|---|---|
| Type | bool |
| Required | No |
| Default | `false` |
| Environment variable | `SYSTEM_ANNOUNCEMENTS[*]__PUBLIC` |

---

### `SYSTEM_ANNOUNCEMENTS[*].type`

Visual style of the announcement banner: 'info' is neutral, 'warning' is yellow, 'alert' is red.

| Property | Value |
|---|---|
| Type | Enum |
| Required | No |
| Default | `"info"` |
| Allowed values | `info` · `warning` · `alert` |
| Environment variable | `SYSTEM_ANNOUNCEMENTS[*]__TYPE` |

---

### `SYSTEM_ANNOUNCEMENTS[*].message`

Text content of the announcement displayed in the web client.

| Property | Value |
|---|---|
| Type | str |
| Required | **Yes** |
| Environment variable | `SYSTEM_ANNOUNCEMENTS[*]__MESSAGE` |

**Examples:**

```yaml
message: Scheduled maintenance on 2025-01-15 from 02:00 to 04:00 UTC.
```

---
