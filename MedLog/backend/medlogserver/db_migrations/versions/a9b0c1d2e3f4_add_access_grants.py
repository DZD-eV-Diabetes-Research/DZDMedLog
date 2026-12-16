"""Add access grants, the access audit log, study keys and expected_auth_source

Introduces the tables of the capability based access model (GitHub issue #426):

* `access_grant`: one role for one user, scoped to the instance, one study or all
  studies, with the source that owns it (`manual`, `legacy`, later `oidc:<slug>`,
  `config`, `provisioning`).
* `access_audit_event`: append only log of access changes. Its user and study columns
  carry no foreign keys, so the log survives deleted users and studies.
* `study.key`: stable slug of a study, filled from the display name and deduplicated
  with a numeric suffix (`baria-ddz-studie`, `baria-ddz-studie-2`, ...).
* `user.expected_auth_source`: nullable, set later for accounts created in advance
  for OIDC users.

Existing rights are copied into grants. Nothing is removed: `user.roles` and
`study_permission` stay untouched until a later revision drops them, so this upgrade
leaves the old data exactly as it was.

`user.roles`: a role string becomes a grant only if it gave that role at migration
time, which means it equals the configured `ADMIN_ROLE_NAME` or
`USERMANAGER_ROLE_NAME`. Any other string (an older default, a demo string, a value
some ROLE_MAPPING produced that matches neither name) gave no rights and is dropped
with a warning and a `migration_dropped` audit event. The OIDC login replaces
`user.roles` completely on every login, so the grant is `legacy` (to be reconciled by
the next OIDC login) when a provider is still configured and the account shows OIDC
use: `last_oidc_login_at` is set (only filled since 1.0.10), an OIDC login record
exists, or the account has no local password (then it can only log in via OIDC).
Otherwise `manual`.

The result depends on the configuration of the process that runs the migration (role
names, OIDC providers). The values used are logged and stored in the `details` of every
audit event of the migration, so run the first start after the upgrade with the
production configuration.

`study_permission`: the highest flag of a row wins (admin, then interviewer, then
viewer); a lower flag next to it is implied by the higher role. Flags listed in
`oidc_managed_permissions` are owned by an OIDC mapping: the highest of them becomes
a `legacy` grant, the highest manually owned flag above viewer becomes an additional
`manual` grant, and a manually owned viewer flag next to an OIDC owned flag is dropped.
Rows without any flag and rows of missing users or studies are skipped.

Every created grant gets one `migrated` audit event. For `legacy` grants `details`
lists the providers that may reconcile it at a later sync. The mapping is read the way
the sync at login translates it, because operators may already have rewritten it when
they start the new version: the study is named by its key or, if that is no key of any
study, by its display name, and a group gives its role keys plus the role of its
highest old flag. The providers whose mapping gives exactly the migrated role on the
study are listed. Only if no provider does, the providers that give a higher role on
the study (viewer < interviewer < study_admin) are listed instead. The sync takes over
a legacy grant only on an exact match and removes it only when the listed provider is
alone, so a provider of a higher role next to the exact one would block the removal,
while without any listed provider nobody would ever remove the grant. A provider that
gives `exporter` does not count as higher than viewer, see STUDY_ROLE_RANK.

Downgrade drops the new tables and columns. The old rights were never changed, so
they are complete again afterwards. Grants created after the upgrade are lost.

Revision ID: a9b0c1d2e3f4
Revises: f8a9b0c1d2e3
Create Date: 2026-12-14 00:00:00.000000

"""

import datetime
import logging
import re
import unicodedata
import uuid
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a9b0c1d2e3f4"
down_revision: Union[str, Sequence[str], None] = "f8a9b0c1d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

# Frozen copies of the values this revision was written against. Later changes to the
# role registry or the slug rules must not change what this migration does.
STUDY_KEY_MAX_LENGTH = 64
STUDY_KEY_FALLBACK = "study"
_TRANSLITERATION = str.maketrans(
    {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "ae", "Ö": "oe", "Ü": "ue", "ß": "ss"}
)

ROLE_ADMIN = "admin"
ROLE_USER_MANAGER = "user_manager"
FLAG_ROLE = {
    "is_study_admin": "study_admin",
    "is_study_interviewer": "interviewer",
    "is_study_viewer": "viewer",
}
# highest first
FLAG_ORDER = ("is_study_admin", "is_study_interviewer", "is_study_viewer")
# The roles the old flags become, lowest first. Only used when no provider gives the
# migrated role exactly: then a provider whose rewritten mapping gives a higher role on the
# study is the one that most likely set the old flag. `exporter` is left out on purpose,
# although it holds every right of viewer: no old flag becomes exporter, so a mapping that
# gives it is a new addition and not the rewrite of the mapping that set a viewer flag.
# Listed for a legacy viewer grant, its sync would remove the viewer right of everybody
# outside its export group.
STUDY_ROLE_RANK = {"viewer": 0, "interviewer": 1, "study_admin": 2}

SOURCE_MANUAL = "manual"
SOURCE_LEGACY = "legacy"
GRANT_REASON = "Bei der Umstellung des Rechtesystems übernommen"
DROPPED_REASON = "Rollenname ohne Wirkung, nicht übernommen"

# Typed table constructs: SQLite stores sa.Uuid as 32 character hex, so plain text SQL
# would compare ids in the wrong format.
user_auth_table = sa.table(
    "user_auth",
    sa.column("user_id", sa.Uuid()),
    sa.column("auth_source_type", sa.String()),
)
user_table = sa.table(
    "user",
    sa.column("id", sa.Uuid()),
    sa.column("user_name", sa.String()),
    sa.column("roles", sa.JSON()),
    sa.column("last_oidc_login_at", sa.DateTime()),
)
study_table = sa.table(
    "study",
    sa.column("id", sa.Uuid()),
    sa.column("display_name", sa.String()),
    sa.column("key", sa.String()),
    sa.column("created_at", sa.DateTime()),
)
study_permission_table = sa.table(
    "study_permission",
    sa.column("user_id", sa.Uuid()),
    sa.column("study_id", sa.Uuid()),
    sa.column("is_study_viewer", sa.Boolean()),
    sa.column("is_study_interviewer", sa.Boolean()),
    sa.column("is_study_admin", sa.Boolean()),
    sa.column("oidc_managed_permissions", sa.JSON()),
)
access_grant_table = sa.table(
    "access_grant",
    sa.column("id", sa.Uuid()),
    sa.column("user_id", sa.Uuid()),
    sa.column("role", sa.String()),
    sa.column("scope", sa.String()),
    sa.column("study_id", sa.Uuid()),
    sa.column("source", sa.String()),
    sa.column("expires_at", sa.DateTime()),
    sa.column("granted_by_user_id", sa.Uuid()),
    sa.column("granted_at", sa.DateTime()),
    sa.column("reason", sa.String()),
)
access_audit_event_table = sa.table(
    "access_audit_event",
    sa.column("id", sa.Uuid()),
    sa.column("at", sa.DateTime()),
    sa.column("actor_user_id", sa.Uuid()),
    sa.column("actor_token_id", sa.Uuid()),
    sa.column("actor_kind", sa.String()),
    sa.column("action", sa.String()),
    sa.column("target_user_id", sa.Uuid()),
    sa.column("study_id", sa.Uuid()),
    sa.column("role", sa.String()),
    sa.column("scope", sa.String()),
    sa.column("source", sa.String()),
    sa.column("reason", sa.String()),
    sa.column("details", sa.JSON()),
)


#####
# helpers
#####


def _inspector() -> sa.Inspector:
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _inspector().has_table(name)


def _has_column(table: str, column: str) -> bool:
    return column in {
        existing_column["name"] for existing_column in _inspector().get_columns(table)
    }


def _has_index(table: str, index: str) -> bool:
    return index in {existing_index["name"] for existing_index in _inspector().get_indexes(table)}


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.timezone.utc).replace(tzinfo=None)


def study_key_base(display_name: Optional[str]) -> str:
    value = (display_name or "").translate(_TRANSLITERATION)
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    value = value[: STUDY_KEY_MAX_LENGTH - 8].strip("-")
    return value or STUDY_KEY_FALLBACK


def unique_study_key(base: str, taken: Set[str]) -> str:
    if base not in taken:
        return base
    number = 2
    while f"{base}-{number}" in taken:
        number += 1
    return f"{base}-{number}"


class _Settings:
    """The parts of the MedLog config the backfill needs."""

    def __init__(self, config) -> None:
        self.admin_role_name: str = config.ADMIN_ROLE_NAME
        self.usermanager_role_name: str = config.USERMANAGER_ROLE_NAME
        self.providers: List[Tuple[str, Dict[str, Dict[str, List[str]]]]] = [
            (provider.get_provider_name_slug(), provider.STUDY_PERMISSION_MAPPING or {})
            for provider in (config.AUTH_OIDC_PROVIDERS or [])
        ]

    def role_for(self, role_string: str) -> Optional[str]:
        # The admin name wins if an operator configured the same name for both.
        if role_string == self.admin_role_name:
            return ROLE_ADMIN
        if role_string == self.usermanager_role_name:
            return ROLE_USER_MANAGER
        return None

    def provider_slugs(self) -> List[str]:
        return [slug for slug, _ in self.providers]

    def as_details(self) -> dict:
        return {
            "admin_role_name": self.admin_role_name,
            "usermanager_role_name": self.usermanager_role_name,
            "oidc_providers": self.provider_slugs(),
        }

    def providers_mapping_study_flag(self, study, flag: str, study_keys: Set[str]) -> List[str]:
        """The providers that may reconcile the legacy grant of `flag` on `study`: those whose
        STUDY_PERMISSION_MAPPING gives exactly the role of `flag` there or, only if none
        does, those that give a higher role there."""
        role = FLAG_ROLE[flag]
        roles_by_provider = [
            (slug, _roles_given_on_study(study_mapping, study, study_keys))
            for slug, study_mapping in self.providers
        ]
        giving_exact_role = [slug for slug, roles in roles_by_provider if role in roles]
        if giving_exact_role:
            return giving_exact_role
        return [
            slug
            for slug, roles in roles_by_provider
            if any(_is_higher_study_role(given, role) for given in roles)
        ]


def _reference_names_study(reference: str, study, study_keys: Set[str]) -> bool:
    # Same order as the sync at login: a reference that is the key of some study means that
    # study, even if it is also the display name of another one.
    if reference == study.key:
        return True
    return reference == study.display_name and reference not in study_keys


def _roles_given_on_study(study_mapping: dict, study, study_keys: Set[str]) -> Set[str]:
    roles: Set[str] = set()
    for reference, groups in study_mapping.items():
        if _reference_names_study(reference, study, study_keys):
            for values in (groups or {}).values():
                roles |= _roles_of_mapped_group(values or [])
    return roles


def _is_higher_study_role(given: str, migrated: str) -> bool:
    # Roles outside the frozen rank (exporter, unknown keys) are never higher.
    return given in STUDY_ROLE_RANK and STUDY_ROLE_RANK[given] > STUDY_ROLE_RANK[migrated]


def _roles_of_mapped_group(values: List[str]) -> Set[str]:
    # Same translation as the sync at login: role keys count as they are, and the old flags
    # of one group become the role of the highest of them only. A role is never widened to
    # the roles below it, because the sync matches grants by their exact role.
    roles = {value for value in values if value not in FLAG_ROLE}
    highest_flag = next((flag for flag in FLAG_ORDER if flag in values), None)
    if highest_flag is not None:
        roles.add(FLAG_ROLE[highest_flag])
    return roles


def _load_settings() -> _Settings:
    # Same placeholders as db_migrations/env.py: the migration needs the role names and
    # the OIDC providers, not the secrets.
    from medlogserver.config import Config

    return _Settings(
        Config(
            SERVER_SESSION_SECRET="PLACEHOLDER_with_64_chars08weozhfkjdshm,ujkghizutg7izulkjfjdet7g",
            ADMIN_USER_PW="PLACEHOLDER",
        )
    )


#####
# schema
#####


def _create_access_grant() -> None:
    if _has_table("access_grant"):
        return
    op.create_table(
        "access_grant",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(length=64), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column(
            "study_id",
            sa.Uuid(),
            sa.ForeignKey("study.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("granted_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("granted_at", sa.DateTime(), nullable=False),
        sa.Column("reason", sa.String(length=1024), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "scope IN ('instance', 'study', 'all_studies')",
            name="ck_access_grant_scope",
        ),
        sa.CheckConstraint(
            "(scope = 'study' AND study_id IS NOT NULL) OR (scope <> 'study' AND study_id IS NULL)",
            name="ck_access_grant_study_iff_study_scope",
        ),
    )
    op.create_index("ix_access_grant_user_id", "access_grant", ["user_id"])
    op.create_index("ix_access_grant_study_id", "access_grant", ["study_id"])
    op.create_index(
        "uq_access_grant_study_scoped",
        "access_grant",
        ["user_id", "role", "study_id", "source"],
        unique=True,
        sqlite_where=sa.text("study_id IS NOT NULL"),
        postgresql_where=sa.text("study_id IS NOT NULL"),
    )
    op.create_index(
        "uq_access_grant_unscoped",
        "access_grant",
        ["user_id", "role", "scope", "source"],
        unique=True,
        sqlite_where=sa.text("study_id IS NULL"),
        postgresql_where=sa.text("study_id IS NULL"),
    )


def _create_access_audit_event() -> None:
    if _has_table("access_audit_event"):
        return
    op.create_table(
        "access_audit_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("actor_token_id", sa.Uuid(), nullable=True),
        sa.Column("actor_kind", sa.String(length=16), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target_user_id", sa.Uuid(), nullable=True),
        sa.Column("study_id", sa.Uuid(), nullable=True),
        sa.Column("role", sa.String(length=64), nullable=True),
        sa.Column("scope", sa.String(length=16), nullable=True),
        sa.Column("source", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.String(length=1024), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in ("at", "action", "target_user_id", "study_id"):
        op.create_index(f"ix_access_audit_event_{column}", "access_audit_event", [column])


def _add_expected_auth_source() -> None:
    if _has_column("user", "expected_auth_source"):
        return
    op.add_column("user", sa.Column("expected_auth_source", sa.String(length=16), nullable=True))


def _add_study_key() -> None:
    bind = op.get_bind()
    if not _has_column("study", "key"):
        op.add_column("study", sa.Column("key", sa.String(length=64), nullable=True))

    taken = set(
        bind.execute(sa.select(study_table.c.key).where(study_table.c.key.is_not(None)))
        .scalars()
        .all()
    )
    missing = bind.execute(
        sa.select(study_table.c.id, study_table.c.display_name)
        .where(study_table.c.key.is_(None))
        .order_by(study_table.c.created_at, study_table.c.id)
    ).all()
    for study_id, display_name in missing:
        key = unique_study_key(study_key_base(display_name), taken)
        taken.add(key)
        bind.execute(sa.update(study_table).where(study_table.c.id == study_id).values(key=key))

    nullable = {
        existing_column["name"]: existing_column["nullable"]
        for existing_column in _inspector().get_columns("study")
    }
    if nullable["key"]:
        if bind.dialect.name == "sqlite":
            with op.batch_alter_table("study") as batch_op:
                batch_op.alter_column("key", existing_type=sa.String(length=64), nullable=False)
        else:
            op.alter_column("study", "key", existing_type=sa.String(length=64), nullable=False)
    if not _has_index("study", "ix_study_key"):
        op.create_index("ix_study_key", "study", ["key"], unique=True)


#####
# backfill
#####


class _Backfill:
    def __init__(self, settings: _Settings, oidc_evidence: Dict[uuid.UUID, str]) -> None:
        self.settings = settings
        # user id -> why the account counts as an OIDC account
        self.oidc_evidence = oidc_evidence
        self.now = _now()
        # (user_id, role, scope, study_id, source) -> grant row and audit details
        self.grants: Dict[tuple, dict] = {}
        self.dropped: List[dict] = []

    def add(self, *, user, role, scope, study, source, origin, providers=None):
        grant_key = (user.id, role, scope, study.id if study else None, source)
        entry = self.grants.get(grant_key)
        if entry is None:
            details = {"user_name": user.user_name, "from": []}
            if study is not None:
                details["study_key"] = study.key
            if source == SOURCE_LEGACY:
                details["oidc_providers"] = sorted(set(providers or []))
            if study is None and user.id in self.oidc_evidence:
                details["oidc_evidence"] = self.oidc_evidence[user.id]
            details["migration_config"] = self.settings.as_details()
            entry = {
                "grant": {
                    "id": uuid.uuid4(),
                    "user_id": user.id,
                    "role": role,
                    "scope": scope,
                    "study_id": study.id if study else None,
                    "source": source,
                    "expires_at": None,
                    "granted_by_user_id": None,
                    "granted_at": self.now,
                    "reason": GRANT_REASON,
                },
                "details": details,
            }
            self.grants[grant_key] = entry
        entry["details"]["from"].append(origin)

    def user_roles(self, users) -> None:
        any_provider = bool(self.settings.providers)
        for user in users:
            for role_string in user.roles or []:
                role = self.settings.role_for(role_string)
                if role is None:
                    log.warning(
                        f"Access migration: role '{role_string}' of user "
                        f"'{user.user_name}' gives no rights and is not migrated"
                    )
                    self.dropped.append({"user": user, "value": role_string, "from": "user.roles"})
                    continue
                legacy = any_provider and user.id in self.oidc_evidence
                self.add(
                    user=user,
                    role=role,
                    scope="instance",
                    study=None,
                    source=SOURCE_LEGACY if legacy else SOURCE_MANUAL,
                    origin=f"user.roles: {role_string}",
                    # the OIDC login applies groups named like the role on every
                    # provider, so every provider may reconcile it
                    providers=self.settings.provider_slugs(),
                )

    def study_permissions(self, rows, users, studies) -> None:
        study_keys = {study.key for study in studies.values()}
        for row in rows:
            user = users.get(row.user_id)
            study = studies.get(row.study_id)
            if user is None or study is None:
                log.warning(
                    f"Access migration: study permission of user '{row.user_id}' on "
                    f"study '{row.study_id}' points to a missing user or study, skipped"
                )
                continue
            managed = set(row.oidc_managed_permissions or [])
            set_flags = [flag for flag in FLAG_ORDER if getattr(row, flag)]
            oidc_flags = [flag for flag in set_flags if flag in managed]
            manual_flags = [flag for flag in set_flags if flag not in managed]
            emit: List[Tuple[str, str]] = []
            if oidc_flags:
                emit.append((oidc_flags[0], SOURCE_LEGACY))
                manual_above_viewer = [flag for flag in manual_flags if flag != "is_study_viewer"]
                if manual_above_viewer:
                    emit.append((manual_above_viewer[0], SOURCE_MANUAL))
            elif manual_flags:
                emit.append((manual_flags[0], SOURCE_MANUAL))
            for flag, source in emit:
                self.add(
                    user=user,
                    role=FLAG_ROLE[flag],
                    scope="study",
                    study=study,
                    source=source,
                    origin=f"study_permission: {flag}",
                    providers=self.settings.providers_mapping_study_flag(study, flag, study_keys),
                )

    def write(self, bind) -> None:
        grant_rows = [entry["grant"] for entry in self.grants.values()]
        audit_rows = [
            {
                "id": uuid.uuid4(),
                "at": self.now,
                "actor_user_id": None,
                "actor_token_id": None,
                "actor_kind": "migration",
                "action": "migrated",
                "target_user_id": entry["grant"]["user_id"],
                "study_id": entry["grant"]["study_id"],
                "role": entry["grant"]["role"],
                "scope": entry["grant"]["scope"],
                "source": entry["grant"]["source"],
                "reason": GRANT_REASON,
                "details": entry["details"],
            }
            for entry in self.grants.values()
        ]
        audit_rows += [
            {
                "id": uuid.uuid4(),
                "at": self.now,
                "actor_user_id": None,
                "actor_token_id": None,
                "actor_kind": "migration",
                "action": "migration_dropped",
                "target_user_id": dropped["user"].id,
                "study_id": None,
                "role": None,
                "scope": None,
                "source": None,
                "reason": DROPPED_REASON,
                "details": {
                    "user_name": dropped["user"].user_name,
                    "value": dropped["value"],
                    "from": dropped["from"],
                    "migration_config": self.settings.as_details(),
                },
            }
            for dropped in self.dropped
        ]
        if grant_rows:
            bind.execute(sa.insert(access_grant_table), grant_rows)
        if audit_rows:
            bind.execute(sa.insert(access_audit_event_table), audit_rows)
        log.info(
            f"Access migration: {len(grant_rows)} grant(s) created, "
            f"{len(self.dropped)} role string(s) without effect dropped"
        )
        if self.dropped and not any(key[2] == "instance" for key in self.grants):
            log.warning(
                "Access migration: no role string matched ADMIN_ROLE_NAME or "
                "USERMANAGER_ROLE_NAME. If this instance uses custom role names, the "
                "migration ran without the production configuration."
            )


def _oidc_evidence(bind, users) -> Dict[uuid.UUID, str]:
    """Accounts that log in via OIDC, with the reason why we think so."""
    # the enum column is native on PostgreSQL: compare as text
    source_type = sa.cast(user_auth_table.c.auth_source_type, sa.String())
    with_password = set(
        bind.execute(
            sa.select(user_auth_table.c.user_id).where(source_type == "basic").distinct()
        ).scalars()
    )
    with_oidc_login = set(
        bind.execute(
            sa.select(user_auth_table.c.user_id).where(source_type == "oidc").distinct()
        ).scalars()
    )
    evidence = {}
    for user in users:
        if user.last_oidc_login_at is not None:
            evidence[user.id] = "last_oidc_login_at"
        elif user.id in with_oidc_login:
            evidence[user.id] = "oidc_login_record"
        elif user.id not in with_password:
            evidence[user.id] = "no_local_password"
    return evidence


def _backfill_grants() -> None:
    bind = op.get_bind()
    if bind.execute(sa.select(sa.func.count()).select_from(access_grant_table)).scalar():
        # already filled (re-run on a database that has grants)
        return
    has_roles = _has_column("user", "roles")
    has_study_permissions = _has_table("study_permission")
    if not (has_roles or has_study_permissions):
        # built from models without the old storage (revision b0c1d2e3f4a5): nothing to copy
        return
    settings = _load_settings()
    log.info(
        "Access migration uses ADMIN_ROLE_NAME='%s', USERMANAGER_ROLE_NAME='%s', OIDC providers %s",
        settings.admin_role_name,
        settings.usermanager_role_name,
        settings.provider_slugs() or "(none)",
    )
    users = {
        row.id: row
        for row in bind.execute(
            sa.select(
                user_table.c.id,
                user_table.c.user_name,
                user_table.c.last_oidc_login_at,
                *([user_table.c.roles] if has_roles else []),
            ).order_by(user_table.c.user_name)
        ).all()
    }
    studies = {
        row.id: row
        for row in bind.execute(
            sa.select(study_table.c.id, study_table.c.display_name, study_table.c.key)
        ).all()
    }
    backfill = _Backfill(settings, _oidc_evidence(bind, users.values()))
    if has_roles:
        backfill.user_roles(users.values())
    if has_study_permissions:
        rows = bind.execute(
            sa.select(study_permission_table).order_by(
                study_permission_table.c.user_id, study_permission_table.c.study_id
            )
        ).all()
        backfill.study_permissions(rows, users, studies)
    backfill.write(bind)


#####
# upgrade / downgrade
#####


def upgrade():
    _create_access_grant()
    _create_access_audit_event()
    _add_expected_auth_source()
    _add_study_key()
    _backfill_grants()


def _drop_column(table: str, column: str) -> None:
    if not _has_column(table, column):
        return
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_column(column)
    else:
        op.drop_column(table, column)


def downgrade():
    if _has_table("access_grant"):
        op.drop_table("access_grant")
    if _has_table("access_audit_event"):
        op.drop_table("access_audit_event")
    if _has_index("study", "ix_study_key"):
        op.drop_index("ix_study_key", table_name="study")
    _drop_column("study", "key")
    _drop_column("user", "expected_auth_source")
