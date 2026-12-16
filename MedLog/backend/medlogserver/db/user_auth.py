# Basics
from typing import AsyncGenerator, Callable, List, Optional, Literal, Sequence, Set

# Libs
import enum
import uuid
import contextlib
from pydantic import SecretStr, Json
from fastapi import Depends, HTTPException, status
from sqlmodel import Field, select, delete, Enum, Column, and_, or_, col, func
import secrets
import datetime

# Internal
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.access_grant import AccessAuditEvent, AccessGrant
from medlogserver.model.user import User
from medlogserver.model.user_session import UserSession
from medlogserver.model.user_auth import (
    UserAuth,
    UserAuthCreate,
    UserAuthUpdate,
    AllowedAuthSchemeType,
    split_api_token,
)
from medlogserver.db._base_crud import create_crud_base
from medlogserver.api.paginator import QueryParamsInterface

log = get_logger()
config = Config()

# `api_token_last_used_at` is informational. Writing it on every request would turn each
# API call of a busy script into a database write.
API_TOKEN_LAST_USED_WRITE_INTERVAL = datetime.timedelta(minutes=1)


class UserAuthCRUD(
    create_crud_base(
        table_model=UserAuth,
        read_model=UserAuth,
        create_model=UserAuthCreate,
        update_model=UserAuthUpdate,
    )
):
    async def list_by_user_id(
        self,
        user_id: str | uuid.UUID,
        filter_auth_source_type: AllowedAuthSchemeType = None,
        filter_oidc_provider_name: str = None,
        raise_exception_if_none: Exception = None,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[UserAuth]:
        query = select(UserAuth).where(UserAuth.user_id == user_id)
        if filter_auth_source_type:
            query = query.where(UserAuth.auth_source_type == filter_auth_source_type)
        if filter_oidc_provider_name:
            query = query.where(
                UserAuth.oidc_provider_slug == filter_oidc_provider_name
            )
        if pagination:
            query = pagination.append_to_query(query)
        results = await self.session.exec(statement=query)
        user_auths: Sequence[UserAuth] = results.all()
        if user_auths is None and raise_exception_if_none:
            raise raise_exception_if_none
        return user_auths

    async def list_by_user_name(
        self,
        user_name: str | uuid.UUID,
        filter_auth_source_type: AllowedAuthSchemeType = None,
        filter_oidc_provider_name: str = None,
        raise_exception_if_none: Exception = None,
        pagination: Optional[QueryParamsInterface] = None,
    ) -> List[UserAuth]:
        query = select(UserAuth).join(User).where(User.user_name == user_name)
        if filter_auth_source_type:
            query = query.where(UserAuth.auth_source_type == filter_auth_source_type)
        if filter_oidc_provider_name:
            query = query.where(
                UserAuth.oidc_provider_slug == filter_oidc_provider_name
            )
        if pagination:
            query = pagination.append_to_query(query)
        results = await self.session.exec(statement=query)
        user: UserAuth | None = results.all()
        if user is None and raise_exception_if_none:
            raise raise_exception_if_none
        return user

    async def get_by_user_id_and_auth_source_and_provider_name(
        self,
        user_id: str | uuid.UUID,
        auth_source: AllowedAuthSchemeType,
        oidc_provider_slug: str = None,
        raise_exception_if_none: Exception = None,
    ) -> UserAuth | None:
        query = select(UserAuth).where(
            and_(
                UserAuth.user_id == user_id,
                UserAuth.auth_source_type == auth_source,
                UserAuth.oidc_provider_slug == oidc_provider_slug,
            )
        )
        results = await self.session.exec(statement=query)
        user_auth: UserAuth | None = results.one_or_none()
        if user_auth is None and raise_exception_if_none:
            raise raise_exception_if_none
        return user_auth

    async def get_basic_auth_source_by_user_id(
        self, user_id: str | uuid.UUID, raise_exception_if_none: Exception = None
    ) -> UserAuth | None:
        query = select(UserAuth).where(
            and_(
                UserAuth.user_id == user_id,
                UserAuth.auth_source_type == AllowedAuthSchemeType.basic,
            )
        )
        results = await self.session.exec(statement=query)
        user_auth: UserAuth | None = results.one_or_none()

        if user_auth is None and raise_exception_if_none:
            raise raise_exception_if_none
        return user_auth

    async def get_basic_auth_source_by_user_name(
        self, user_name: str, raise_exception_if_none: Exception = None
    ) -> UserAuth | None:
        query = select(User).where(User.user_name == user_name)
        results = await self.session.exec(statement=query)
        user: User | None = results.one_or_none()
        if not user and raise_exception_if_none:
            raise raise_exception_if_none
        return await self.get_basic_auth_source_by_user_id(
            user.id, raise_exception_if_none=raise_exception_if_none
        )

    async def get_api_token_by_id(
        self, token_id: str, raise_exception_if_none: Exception = None
    ) -> UserAuth | None:
        query = select(UserAuth).where(
            and_(
                UserAuth.auth_source_type == AllowedAuthSchemeType.api_token,
                UserAuth.api_token_id == token_id,
            )
        )
        results = await self.session.exec(statement=query)
        user_auth: UserAuth | None = results.one_or_none()
        if user_auth is None and raise_exception_if_none:
            raise raise_exception_if_none
        return user_auth

    async def list_api_tokens_by_user_id(
        self, user_id: str | uuid.UUID
    ) -> Sequence[UserAuth]:
        """All api tokens of a user, newest first."""
        query = (
            select(UserAuth)
            .where(
                and_(
                    UserAuth.user_id == user_id,
                    UserAuth.auth_source_type == AllowedAuthSchemeType.api_token,
                )
            )
            .order_by(UserAuth.created_at.desc())
        )
        results = await self.session.exec(statement=query)
        return results.all()

    async def get_api_token_of_user(
        self, user_id: uuid.UUID, user_auth_id: uuid.UUID
    ) -> UserAuth | None:
        """The api token with the id `user_auth_id`, if it belongs to the user. Never returns
        passwords or OIDC logins, even if the id belongs to one of them."""
        query = select(UserAuth).where(
            and_(
                UserAuth.id == user_auth_id,
                UserAuth.user_id == user_id,
                UserAuth.auth_source_type == AllowedAuthSchemeType.api_token,
            )
        )
        results = await self.session.exec(statement=query)
        return results.one_or_none()

    async def count_unexpired_managed_api_tokens(self, user_id: uuid.UUID) -> int:
        now = int(datetime.datetime.now(tz=datetime.UTC).timestamp())
        query = select(func.count()).where(
            and_(
                UserAuth.user_id == user_id,
                UserAuth.auth_source_type == AllowedAuthSchemeType.api_token,
                col(UserAuth.api_token_source_user_auth_id).is_(None),
                or_(
                    col(UserAuth.expires_at_epoch_time).is_(None),
                    col(UserAuth.expires_at_epoch_time) >= now,
                ),
            )
        )
        results = await self.session.exec(statement=query)
        return results.one()

    async def record_api_token_use(self, user_auth: UserAuth, token: str) -> None:
        """Bookkeeping after `token` was verified against `user_auth`.

        - Sets `api_token_last_used_at`, at most once per `API_TOKEN_LAST_USED_WRITE_INTERVAL`.
        - Rehashes a token still stored with the former slow PBKDF2 hash to SHA-256. The
          plain token is only known in this moment, so this is the one chance to migrate it.
        """
        changed = False
        if user_auth.api_token_hash_is_legacy():
            _, secret = split_api_token(token)
            user_auth.set_api_token(secret)
            changed = True
        now = datetime.datetime.now(tz=datetime.UTC).replace(tzinfo=None)
        last_used_at = user_auth.api_token_last_used_at
        if (
            last_used_at is None
            or now - last_used_at >= API_TOKEN_LAST_USED_WRITE_INTERVAL
        ):
            user_auth.api_token_last_used_at = now
            changed = True
        if changed:
            self.session.add(user_auth)
            await self.session.commit()

    async def create(
        self,
        user_auth_create: UserAuthCreate,
        exists_ok: bool = False,
        custom_exception_if_basic_pw_auth_exists: Exception = None,
    ) -> UserAuth:
        if user_auth_create.auth_source_type == AllowedAuthSchemeType.basic:
            existing_user_basic_pw_auth = (
                await self.get_by_user_id_and_auth_source_and_provider_name(
                    user_id=user_auth_create.user_id,
                    auth_source=user_auth_create.auth_source_type,
                )
            )
            if existing_user_basic_pw_auth:
                if exists_ok:
                    return existing_user_basic_pw_auth
                raise (
                    custom_exception_if_basic_pw_auth_exists
                    if custom_exception_if_basic_pw_auth_exists
                    else ValueError(
                        "Basic Password Auth for user allready created. Please update the existing one."
                    )
                )

        user_auth = UserAuth.from_update_or_create_object(user_auth_create)
        log.debug(
            f"Create user auth '{user_auth.id}' ({user_auth.auth_source_type}) for user '{user_auth.user_id}'"
        )
        self.session.add(user_auth)
        await self.session.commit()
        await self.session.refresh(user_auth)
        return user_auth

    async def create_password_login_with_audit_event_unless_exists(
        self, user_auth_create: UserAuthCreate, audit_event
    ) -> Optional[UserAuth]:
        """Store a basic password login and its audit event in one transaction, unless the
        user has a password login already: then nothing is written and None is returned."""
        existing = await self.get_by_user_id_and_auth_source_and_provider_name(
            user_id=user_auth_create.user_id, auth_source=AllowedAuthSchemeType.basic
        )
        if existing is not None:
            return None
        user_auth = UserAuth.from_update_or_create_object(user_auth_create)
        self.session.add(user_auth)
        self.session.add(audit_event)
        await self.session.commit()
        await self.session.refresh(user_auth)
        return user_auth

    async def delete_password_logins_managed_tokens_and_grants_with_audit_events(
        self,
        password_login_ids: List[uuid.UUID],
        managed_api_token_ids: List[uuid.UUID],
        grant_ids: List[uuid.UUID],
        events_for_applied_changes: Callable[
            [Set[uuid.UUID], Set[uuid.UUID], Set[uuid.UUID]], List[AccessAuditEvent]
        ],
    ) -> None:
        """Delete password logins, managed API tokens and grants of one account and store the
        audit events, in one transaction. The sessions of the logins go with them (they refer
        to the login), and so do the API tokens of the token login derived from them, which
        would no longer authenticate anyway.

        A parallel request may have deleted some rows first, so `events_for_applied_changes`
        gets the ids of the logins, managed tokens and grants this call really deleted.
        """
        deleted_login_ids: Set[uuid.UUID] = set()
        deleted_token_ids: Set[uuid.UUID] = set()
        deleted_grant_ids: Set[uuid.UUID] = set()
        if password_login_ids or managed_api_token_ids:
            await self.session.exec(
                delete(UserSession).where(
                    UserSession.user_auth_id.in_(password_login_ids + managed_api_token_ids)
                )
            )
        if password_login_ids:
            await self.session.exec(
                delete(UserAuth).where(
                    UserAuth.auth_source_type == AllowedAuthSchemeType.api_token,
                    UserAuth.api_token_source_user_auth_id.in_(password_login_ids),
                )
            )
            result = await self.session.execute(
                delete(UserAuth)
                .where(
                    UserAuth.id.in_(password_login_ids),
                    UserAuth.auth_source_type == AllowedAuthSchemeType.basic,
                )
                .returning(UserAuth.id)
            )
            deleted_login_ids = set(result.scalars().all())
        if managed_api_token_ids:
            result = await self.session.execute(
                delete(UserAuth)
                .where(
                    UserAuth.id.in_(managed_api_token_ids),
                    UserAuth.auth_source_type == AllowedAuthSchemeType.api_token,
                    col(UserAuth.api_token_source_user_auth_id).is_(None),
                )
                .returning(UserAuth.id)
            )
            deleted_token_ids = set(result.scalars().all())
        if grant_ids:
            result = await self.session.execute(
                delete(AccessGrant).where(AccessGrant.id.in_(grant_ids)).returning(AccessGrant.id)
            )
            deleted_grant_ids = set(result.scalars().all())
        for event in events_for_applied_changes(
            deleted_login_ids, deleted_token_ids, deleted_grant_ids
        ):
            self.session.add(event)
        await self.session.commit()

    async def create_api_token_with_audit_event(
        self, token_create: UserAuthCreate, audit_event
    ) -> UserAuth:
        """Store a new API token and its audit event in one transaction. The event gets the
        id of the token in `details.token_id`."""
        token = UserAuth.from_update_or_create_object(token_create)
        audit_event.details = {**(audit_event.details or {}), "token_id": str(token.id)}
        self.session.add(token)
        self.session.add(audit_event)
        await self.session.commit()
        await self.session.refresh(token)
        return token

    async def delete(
        self, id: str | uuid.UUID, raise_exception_if_not_exists=None
    ) -> None | Literal[True]:
        user_auth = select(UserAuth).where(UserAuth.id == id)
        if user_auth is None and raise_exception_if_not_exists:
            raise raise_exception_if_not_exists
        else:
            query = delete(UserAuth).where(UserAuth.id == id)
            await self.session.exec(statement=query)
            await self.session.commit()
            return True

    async def update(
        self,
        user_auth_update: UserAuthUpdate,
        id_: str | uuid.UUID = None,
        custom_expception_if_not_exists: Exception = None,
    ) -> UserAuth:
        existing_user_auth = await self.session.get(UserAuth, id_)

        if not existing_user_auth:
            raise (
                custom_expception_if_not_exists
                if custom_expception_if_not_exists
                else ValueError(f"UserAuth with id {id_} not found")
            )
        existing_user_auth.update_secrets(user_auth_update)
        self.session.add(existing_user_auth)
        await self.session.commit()
        await self.session.refresh(existing_user_auth)
        return existing_user_auth
