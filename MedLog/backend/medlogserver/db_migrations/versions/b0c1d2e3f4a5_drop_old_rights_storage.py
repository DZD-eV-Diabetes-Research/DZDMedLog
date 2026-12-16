"""Drop the old rights storage: `user.roles` and the `study_permission` table

Since revision `a9b0c1d2e3f4` rights live in `access_grant`; that revision copied the old
rights into grants. The server no longer reads or writes the old storage (GitHub issue #426).

Downgrade creates the old structures again and fills them from the grants, so a server of
the previous version finds the rights it can express:

* an unexpired instance grant of `admin` or `user_manager` becomes the configured
  `ADMIN_ROLE_NAME` or `USERMANAGER_ROLE_NAME` in `user.roles`,
* an unexpired study grant of `viewer`, `interviewer` or `study_admin` sets the flag of the
  role and the flags below it in the `study_permission` row of user and study,
* flags of grants from an identity provider (`oidc:*`) or of unclear origin (`legacy`) are
  listed in `oidc_managed_permissions`, so that upgrading again gives the same grants (with
  one exception, see below): the own flag of such a role unless a manual grant has the same
  role, a lower flag only if no manual grant sets it. Grants of a provider come back as
  `legacy`; the next login of the person takes them over as `oidc:<slug>` grants again.

  The exception: a manual `viewer` grant next to a provider grant of a higher study role is
  lost. The old storage holds it as a viewer flag next to a provider owned flag, and
  revision `a9b0c1d2e3f4` drops such a viewer flag, so upgrading again gives only the
  provider grant.

Other grants (exporter, study coordination, grants on all studies) have no old form; they
are logged and stay only in `access_grant`, which the downgrade of `a9b0c1d2e3f4` drops.

Revision ID: b0c1d2e3f4a5
Revises: a9b0c1d2e3f4
Create Date: 2026-12-16 00:00:00.000000

"""

import datetime
import logging
import uuid
from typing import Dict, List, Sequence, Tuple, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b0c1d2e3f4a5"
down_revision: Union[str, Sequence[str], None] = "a9b0c1d2e3f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

# Frozen copies of the values this revision was written against.
INSTANCE_ROLES = ("admin", "user_manager")
# the flags each study role sets, the role's own flag first
STUDY_ROLE_FLAGS = {
    "viewer": ("is_study_viewer",),
    "interviewer": ("is_study_interviewer", "is_study_viewer"),
    "study_admin": ("is_study_admin", "is_study_interviewer", "is_study_viewer"),
}
FLAGS = ("is_study_viewer", "is_study_interviewer", "is_study_admin")
SOURCE_LEGACY = "legacy"
SOURCE_OIDC_PREFIX = "oidc:"

# Typed table constructs: SQLite stores sa.Uuid as 32 character hex.
access_grant_table = sa.table(
    "access_grant",
    sa.column("user_id", sa.Uuid()),
    sa.column("role", sa.String()),
    sa.column("scope", sa.String()),
    sa.column("study_id", sa.Uuid()),
    sa.column("source", sa.String()),
    sa.column("expires_at", sa.DateTime()),
)
user_table = sa.table(
    "user",
    sa.column("id", sa.Uuid()),
    sa.column("roles", sa.JSON()),
)
study_permission_table = sa.table(
    "study_permission",
    sa.column("id", sa.Uuid()),
    sa.column("user_id", sa.Uuid()),
    sa.column("study_id", sa.Uuid()),
    sa.column("is_study_viewer", sa.Boolean()),
    sa.column("is_study_interviewer", sa.Boolean()),
    sa.column("is_study_admin", sa.Boolean()),
    sa.column("oidc_managed_permissions", sa.JSON()),
)


def _inspector() -> sa.Inspector:
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _inspector().has_table(name)


def _has_column(table: str, column: str) -> bool:
    return column in {existing["name"] for existing in _inspector().get_columns(table)}


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.timezone.utc).replace(tzinfo=None)


def upgrade():
    # Both checks: a database built from the current models (create_all) never had them.
    if _has_table("study_permission"):
        op.drop_table("study_permission")
    if _has_column("user", "roles"):
        if op.get_bind().dialect.name == "sqlite":
            with op.batch_alter_table("user") as batch_op:
                batch_op.drop_column("roles")
        else:
            op.drop_column("user", "roles")


#####
# downgrade
#####


def _load_role_names() -> Dict[str, str]:
    # Same placeholders as db_migrations/env.py: only the role names are needed.
    from medlogserver.config import Config

    config = Config(
        SERVER_SESSION_SECRET="PLACEHOLDER_with_64_chars08weozhfkjdshm,ujkghizutg7izulkjfjdet7g",
        ADMIN_USER_PW="PLACEHOLDER",
    )
    return {"admin": config.ADMIN_ROLE_NAME, "user_manager": config.USERMANAGER_ROLE_NAME}


def _create_old_structures() -> None:
    if not _has_column("user", "roles"):
        op.add_column("user", sa.Column("roles", sa.JSON(), nullable=True))
    if not _has_table("study_permission"):
        op.create_table(
            "study_permission",
            sa.Column("is_study_viewer", sa.Boolean(), nullable=False),
            sa.Column("is_study_interviewer", sa.Boolean(), nullable=False),
            sa.Column("is_study_admin", sa.Boolean(), nullable=False),
            sa.Column("study_id", sa.Uuid(), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("oidc_managed_permissions", sa.JSON(), nullable=True),
            sa.ForeignKeyConstraint(["study_id"], ["study.id"]),
            sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "study_id", "user_id", name="One permission entry per user/study only"
            ),
        )
        op.create_index(op.f("ix_study_permission_id"), "study_permission", ["id"], unique=True)


def _is_from_identity_provider(source: str) -> bool:
    return source == SOURCE_LEGACY or source.startswith(SOURCE_OIDC_PREFIX)


class _PermissionRow:
    """The flags one user gets on one study, and which of them an identity provider owns."""

    def __init__(self) -> None:
        self.manual_own_flags = set()
        self.manual_flags = set()
        self.provider_own_flags = set()
        self.provider_flags = set()

    def add(self, role: str, source: str) -> None:
        flags = STUDY_ROLE_FLAGS[role]
        if _is_from_identity_provider(source):
            self.provider_own_flags.add(flags[0])
            self.provider_flags.update(flags)
        else:
            self.manual_own_flags.add(flags[0])
            self.manual_flags.update(flags)

    def as_values(self) -> dict:
        flags = self.manual_flags | self.provider_flags
        managed = (self.provider_own_flags - self.manual_own_flags) | (
            self.provider_flags - self.provider_own_flags - self.manual_flags
        )
        return {flag: flag in flags for flag in FLAGS} | {
            "oidc_managed_permissions": [flag for flag in FLAGS if flag in managed]
        }


def _rows_from_grants(
    grants, role_names: Dict[str, str]
) -> Tuple[Dict[uuid.UUID, List[str]], Dict[Tuple[uuid.UUID, uuid.UUID], _PermissionRow], int]:
    """The role strings per user, the permission rows per (user, study), and how many grants
    have no old form."""
    roles_by_user: Dict[uuid.UUID, List[str]] = {}
    rows: Dict[Tuple[uuid.UUID, uuid.UUID], _PermissionRow] = {}
    without_old_form = 0
    for grant in grants:
        if grant.scope == "instance" and grant.role in INSTANCE_ROLES:
            role_strings = roles_by_user.setdefault(grant.user_id, [])
            if role_names[grant.role] not in role_strings:
                role_strings.append(role_names[grant.role])
        elif grant.scope == "study" and grant.role in STUDY_ROLE_FLAGS:
            rows.setdefault((grant.user_id, grant.study_id), _PermissionRow()).add(
                grant.role, grant.source
            )
        else:
            without_old_form += 1
    return roles_by_user, rows, without_old_form


def _fill_old_structures_from_grants() -> None:
    if not _has_table("access_grant"):
        return
    bind = op.get_bind()
    now = _now()
    grants = bind.execute(
        sa.select(access_grant_table).where(
            sa.or_(access_grant_table.c.expires_at.is_(None), access_grant_table.c.expires_at > now)
        )
    ).all()
    roles_by_user, rows, without_old_form = _rows_from_grants(grants, _load_role_names())
    bind.execute(sa.update(user_table).values(roles=[]))
    for user_id, role_strings in roles_by_user.items():
        bind.execute(
            sa.update(user_table).where(user_table.c.id == user_id).values(roles=role_strings)
        )
    if rows:
        bind.execute(
            sa.insert(study_permission_table),
            [
                {"id": uuid.uuid4(), "user_id": user_id, "study_id": study_id, **row.as_values()}
                for (user_id, study_id), row in rows.items()
            ],
        )
    if without_old_form:
        log.warning(
            "%s grant(s) have no form in the old rights storage (exporter, study "
            "coordination, grants on all studies) and are not restored.",
            without_old_form,
        )


def downgrade():
    _create_old_structures()
    _fill_old_structures_from_grants()
