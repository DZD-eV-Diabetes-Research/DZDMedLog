"""Command line access to rights, for when nobody can log in as administrator any more.

Inside the container: `python ./main.py access grant --user NAME --role admin --reason "..."`.
Whoever can run commands in the container owns the instance anyway, so the commands need no
login. Every change is written to the audit log with actor kind `cli`.

* `access grant`: give an instance role (break-glass). In `idp` mode only with `--expires`,
  at most `ACCESS_BREAK_GLASS_MAX_DAYS` ahead, like an emergency grant through the API.
  With `--reactivate` on the account that holds the admin role from the configuration
  (`ADMIN_USER_NAME`) it only reactivates the account: that role never ends and covers every
  instance role, so no grant is added and no `--expires` is needed, also in `idp` mode.
* `access list`: the stored grants of one account.
* `access report`: manual grants on studies that an OpenID Connect provider maps. Grants made
  before the provider was tracked per grant can not be told apart from manual ones; review
  them after the upgrade.
"""

import argparse
import asyncio
import datetime
import sys
from typing import List, Optional, TextIO

from medlogserver.access.accounts import describe_live_grants
from medlogserver.access.audit import audit_event_without_user, grant_audit_fields
from medlogserver.access.grants import permanent_admin_ids
from medlogserver.access.mode import (
    AccessManagementMode,
    get_access_management_mode,
    get_break_glass_max_days,
)
from medlogserver.access.resolver import as_naive_utc
from medlogserver.access.roles import ROLES, GrantScope, GrantSource, RoleKey
from medlogserver.config import Config
from medlogserver.model._base_model import get_now_datetime_witout_timezone
from medlogserver.model.access_grant import AccessGrant, AuditAction, AuditActorKind
from medlogserver.model.user import User, UserUpdateByAdmin

INSTANCE_ROLE_KEYS = [role.key for role in ROLES.values() if not role.is_study_role()]


class CommandRefused(Exception):
    """A command that can not run as given. The message is printed, the exit code is 1."""


def add_access_commands(subparsers) -> None:
    access = subparsers.add_parser(
        "access", help="Grant and list rights without logging in (break-glass)."
    )
    commands = access.add_subparsers(dest="access_command", required=True)

    grant = commands.add_parser("grant", help="Give an account an instance role.")
    grant.add_argument("--user", required=True, help="User name of the account.")
    grant.add_argument("--role", required=True, choices=INSTANCE_ROLE_KEYS)
    grant.add_argument("--reason", required=True, help="Why, for the audit log.")
    grant.add_argument(
        "--expires",
        type=_parse_datetime,
        help=(
            "End of the grant, ISO 8601 (e.g. 2026-12-24T18:00, UTC unless an offset is "
            "given). Required in idp mode, at most ACCESS_BREAK_GLASS_MAX_DAYS days ahead, "
            "unless --reactivate only reactivates the account from ADMIN_USER_NAME."
        ),
    )
    grant.add_argument(
        "--reactivate",
        action="store_true",
        help=(
            "Reactivate the account if it is deactivated. On the account that holds the admin "
            "role from the configuration (ADMIN_USER_NAME) this only reactivates it: no grant "
            "is added and --expires is not needed."
        ),
    )

    listing = commands.add_parser("list", help="Show the stored grants of an account.")
    listing.add_argument("--user", required=True, help="User name of the account.")

    commands.add_parser(
        "report",
        help="Show manual grants on studies that an OpenID Connect provider maps.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser("medlogserver")
    add_access_commands(parser.add_subparsers(dest="command", required=True))
    return parser


def run_cli(argv: List[str], output: TextIO = sys.stdout, errors: TextIO = sys.stderr) -> int:
    """Parse `argv` (starting with `access`) and run the command. Returns the exit code."""
    arguments = build_parser().parse_args(argv)
    return run_access_command(arguments, output, errors)


def run_access_command(
    arguments: argparse.Namespace, output: TextIO = sys.stdout, errors: TextIO = sys.stderr
) -> int:
    commands = {"grant": grant_role, "list": list_grants, "report": report_manual_grants}
    try:
        asyncio.run(commands[arguments.access_command](arguments, output))
    except CommandRefused as refusal:
        print(f"Error: {refusal}", file=errors)
        return 1
    return 0


def _parse_datetime(value: str) -> datetime.datetime:
    try:
        return as_naive_utc(datetime.datetime.fromisoformat(value))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 date and time: '{value}'")


async def _load_user(user_crud, user_name: str) -> User:
    user = await user_crud.get_by_user_name(user_name, show_deactivated=True)
    if user is None:
        raise CommandRefused(f"There is no account with the user name '{user_name}'.")
    return user


def _assert_expiry_allowed(
    expires_at: Optional[datetime.datetime], mode: AccessManagementMode, now: datetime.datetime
) -> None:
    if expires_at is not None and expires_at <= now:
        raise CommandRefused("--expires lies in the past.")
    if mode != AccessManagementMode.IDP:
        return
    max_days = get_break_glass_max_days()
    latest = now + datetime.timedelta(days=max_days)
    if expires_at is None or expires_at > latest:
        raise CommandRefused(
            "The identity provider manages rights on this instance (idp mode). A grant from "
            f"the command line needs --expires at most {max_days} days ahead."
        )


async def grant_role(arguments: argparse.Namespace, output: TextIO) -> None:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
    from medlogserver.db.user import UserCRUD

    now = get_now_datetime_witout_timezone()
    mode = get_access_management_mode()
    async with get_async_session_context() as session:
        user_crud = UserCRUD(session)
        grant_crud = AccessGrantCRUD(session)
        user = await _load_user(user_crud, arguments.user)
        if arguments.reactivate and await _holds_config_admin_grant(grant_crud, user):
            await _only_reactivate_config_admin(
                arguments, user, user_crud, grant_crud, AccessAuditEventCRUD(session), now, output
            )
            return
        _assert_expiry_allowed(arguments.expires, mode, now)
        if user.deactivated and not arguments.reactivate:
            raise CommandRefused(
                f"The account '{user.user_name}' is deactivated. Add --reactivate to "
                "reactivate it together with the grant."
            )
        if user.deactivated:
            # Before looking at the grants: a deactivated administrator still holds the admin
            # grant, and reactivating the account is what ends the lockout then.
            await _reactivate(
                user, arguments.reason, user_crud, grant_crud, AccessAuditEventCRUD(session), now
            )
            print(f"Reactivated the account '{user.user_name}'.", file=output)
        same_grant = await grant_crud.find_same_grant(
            user.id, arguments.role, GrantScope.INSTANCE, None, GrantSource.MANUAL
        )
        if same_grant is not None and (
            same_grant.expires_at is None or same_grant.expires_at > now
        ):
            print(
                f"'{user.user_name}' already holds {arguments.role} (grant {same_grant.id}).",
                file=output,
            )
            return
        await _warn_if_no_permanent_admin_remains(arguments, grant_crud, now, output)
        grant = AccessGrant(
            user_id=user.id,
            role=arguments.role,
            scope=GrantScope.INSTANCE,
            source=GrantSource.MANUAL,
            expires_at=arguments.expires,
            reason=arguments.reason,
        )
        extra_details = {"break_glass": True} if mode == AccessManagementMode.IDP else None
        event = audit_event_without_user(
            AuditActorKind.CLI,
            AuditAction.GRANT_CREATED,
            reason=arguments.reason,
            **grant_audit_fields(grant, user.user_name, None, extra_details),
        )
        await grant_crud.create_with_audit_event(grant, event, replacing=same_grant)
    ends = f", ends {arguments.expires.isoformat()} UTC" if arguments.expires else ""
    print(f"Granted {arguments.role} to '{user.user_name}' (grant {grant.id}{ends}).", file=output)


async def _holds_config_admin_grant(grant_crud, user: User) -> bool:
    config_admin_grant = await grant_crud.find_same_grant(
        user.id, RoleKey.ADMIN, GrantScope.INSTANCE, None, GrantSource.CONFIG
    )
    return config_admin_grant is not None


async def _only_reactivate_config_admin(
    arguments: argparse.Namespace, user: User, user_crud, grant_crud, audit_crud, now, output
) -> None:
    """The admin role from the configuration never ends and covers every instance role. A
    further grant would add nothing but an expiring copy, and idp mode would ask for an end
    the operator has no use for. Reactivating the account is all that ends the lockout."""
    if arguments.expires is not None:
        print("Note: --expires is not used, no grant is added.", file=output)
    if user.deactivated:
        await _reactivate(user, arguments.reason, user_crud, grant_crud, audit_crud, now)
        print(f"Reactivated the account '{user.user_name}'.", file=output)
    else:
        print(f"The account '{user.user_name}' is active.", file=output)
    print(
        f"'{user.user_name}' holds admin from the configuration (ADMIN_USER_NAME) without an "
        "end: no grant is added.",
        file=output,
    )


async def _reactivate(user: User, reason: str, user_crud, grant_crud, audit_crud, now) -> None:
    audit_crud.add_to_transaction(
        audit_event_without_user(
            AuditActorKind.CLI,
            AuditAction.USER_REACTIVATED,
            reason=reason,
            target_user_id=user.id,
            details={
                "user_name": user.user_name,
                "grants_live_again": await describe_live_grants(grant_crud, user, now),
            },
        )
    )
    await user_crud.update(UserUpdateByAdmin(deactivated=False), user_id=user.id)


async def _warn_if_no_permanent_admin_remains(
    arguments: argparse.Namespace, grant_crud, now, output: TextIO
) -> None:
    """Through the API an admin grant with an end needs another admin without one. The
    command line is the way out of a lockout, so it only warns."""
    if arguments.role != RoleKey.ADMIN or arguments.expires is None:
        return
    if not await permanent_admin_ids(grant_crud, now):
        print(
            "Warning: no active administrator without an end remains. Give somebody the "
            "admin role without --expires before this grant ends.",
            file=output,
        )


async def list_grants(arguments: argparse.Namespace, output: TextIO) -> None:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.access_grant import AccessGrantCRUD
    from medlogserver.db.user import UserCRUD

    now = get_now_datetime_witout_timezone()
    async with get_async_session_context() as session:
        user = await _load_user(UserCRUD(session), arguments.user)
        rows = await AccessGrantCRUD(session).list_of_user_with_studies(user.id)
    state = " (deactivated)" if user.deactivated else ""
    print(f"Grants of '{user.user_name}'{state}: {len(rows)}", file=output)
    for grant, study in rows:
        print(_grant_line(grant, study.key if study is not None else None, now), file=output)


def _grant_line(grant: AccessGrant, study_key: Optional[str], now: datetime.datetime) -> str:
    if grant.expires_at is None:
        ends = "no end"
    elif grant.expires_at <= now:
        ends = f"EXPIRED {grant.expires_at.isoformat()}"
    else:
        ends = f"ends {grant.expires_at.isoformat()}"
    return "  ".join([grant.role, grant.scope, study_key or "-", grant.source, ends, str(grant.id)])


async def report_manual_grants(arguments: argparse.Namespace, output: TextIO) -> None:
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.access_grant import AccessAuditEventCRUD, AccessGrantCRUD
    from medlogserver.db.study import StudyCRUD

    providers_by_mapping_key = _providers_by_study_mapping_key(Config())
    if not providers_by_mapping_key:
        print("No OpenID Connect provider maps studies: nothing to review.", file=output)
        return
    async with get_async_session_context() as session:
        studies = await StudyCRUD(session).list(show_deactivated=True)
        providers_by_study_id = {}
        for mapping_key, providers in providers_by_mapping_key.items():
            matches = [study for study in studies if mapping_key in (study.key, study.display_name)]
            if not matches:
                print(f"Warning: no study matches the mapping key '{mapping_key}'.", file=output)
            for study in matches:
                providers_by_study_id.setdefault(study.id, set()).update(providers)
        rows = await AccessGrantCRUD(session).list_study_grants_with_holders(
            set(providers_by_study_id), GrantSource.MANUAL
        )
        migrated = await AccessAuditEventCRUD(session).list_grant_origins_of_migration()
    print(f"Manual grants on studies an OpenID Connect provider maps: {len(rows)}", file=output)
    for grant, holder, study in rows:
        origin = (
            "from the migration"
            if (grant.user_id, grant.study_id, grant.role) in migrated
            else "granted in MedLog"
        )
        print(
            "  ".join(
                [
                    holder.user_name,
                    grant.role,
                    study.key,
                    f"'{study.display_name}'",
                    "providers: " + ",".join(sorted(providers_by_study_id[study.id])),
                    f"granted {grant.granted_at.isoformat()}",
                    origin,
                    str(grant.id),
                ]
            ),
            file=output,
        )


def _providers_by_study_mapping_key(config: Config) -> dict:
    providers_by_key = {}
    for provider in config.AUTH_OIDC_PROVIDERS or []:
        for mapping_key in provider.STUDY_PERMISSION_MAPPING or {}:
            providers_by_key.setdefault(mapping_key, set()).add(provider.get_provider_name_slug())
    return providers_by_key
