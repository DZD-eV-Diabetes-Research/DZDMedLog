"""Group changes at the identity provider reach running browser sessions when MedLog renews
their access token. Live server with the OIDC mock (see `conftest._start_oidc_mock`).

No test waits for a token to run out: the tests mark the stored login as expired in the shared
database, and the next request renews it for real at the mock. The mock answers every renewal
with a fresh ID token that carries the user's current groups.
"""

import asyncio
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Set, Tuple

import requests
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from access_test_helpers import Actor, grant_role_directly, list_audit_events, unique_name
from statics import (
    OIDC_TEST_INTERVIEWER_GROUP,
    OIDC_TEST_NONEXISTENT_STUDY_NAME,
    OIDC_TEST_PROVIDER_SLUG,
    OIDC_TEST_STUDY_ADMIN_GROUP,
    OIDC_TEST_STUDY_NAME,
)
from utils import get_medlogserver_base_url, oidc_login_get_session, req

OIDC_SOURCE = f"oidc:{OIDC_TEST_PROVIDER_SLUG}"


def _set_mock_user(sub: str, userinfo_claims: Dict) -> None:
    userinfo = {"name": sub, "email": f"{sub}@test.com", "email_verified": True}
    userinfo.update(userinfo_claims)
    requests.put(
        f"{os.environ['OIDC_MOCK_SERVER_URL']}/users/{sub}",
        json={"sub": sub, "userinfo": userinfo},
        timeout=10,
    ).raise_for_status()


def _set_mock_groups(sub: str, groups) -> None:
    _set_mock_user(sub, {"groups": groups})


def _session_id(http_session: requests.Session) -> uuid.UUID:
    return uuid.UUID(
        next(
            value
            for name, value in http_session.cookies.get_dict().items()
            if name.startswith("session_")
        )
    )


async def _with_database(work):
    engine = create_async_engine(os.environ["SQL_DATABASE_URL"], poolclass=NullPool)
    try:
        async with AsyncSession(engine) as session:
            return await work(session)
    finally:
        await engine.dispose()


def _login_record_of(http_session: requests.Session):
    """The OIDC login record (`user_auth`) behind a browser session, read fresh."""
    from medlogserver.model.user_auth import UserAuth
    from medlogserver.model.user_session import UserSession

    session_id = _session_id(http_session)

    async def read(session):
        user_session = (
            await session.exec(select(UserSession).where(UserSession.id == session_id))
        ).one()
        return (
            await session.exec(select(UserAuth).where(UserAuth.id == user_session.user_auth_id))
        ).one()

    return asyncio.run(_with_database(read))


def _expire_login_of(http_session: requests.Session) -> None:
    """Make the next request of this browser session renew its access token."""
    from medlogserver.model.user_auth import UserAuth

    login_record_id = _login_record_of(http_session).id

    async def expire(session):
        login_record = (
            await session.exec(select(UserAuth).where(UserAuth.id == login_record_id))
        ).one()
        login_record.expires_at_epoch_time = 1
        session.add(login_record)
        await session.commit()

    asyncio.run(_with_database(expire))


def _oidc_logins_of(user_id: str) -> List:
    from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuth

    async def read(session):
        return (
            await session.exec(
                select(UserAuth).where(
                    UserAuth.user_id == uuid.UUID(user_id),
                    UserAuth.auth_source_type == AllowedAuthSchemeType.oidc,
                )
            )
        ).all()

    return list(asyncio.run(_with_database(read)))


def _get_or_create_study(display_name: str) -> str:
    """The id of the study with this display name. The mapped study exists only after some
    earlier mapped login, so the test creates it when it runs first."""
    created = req(
        "api/study",
        method="post",
        b={"display_name": display_name},
        tolerated_error_codes=[409],
    )
    if "id" in created:
        return created["id"]
    return _study_id_by_display_name(display_name)


def _study_id_by_display_name(display_name: str) -> str:
    page = req("api/study", q={"limit": 10000, "show_deactivated": True})
    return next(study["id"] for study in page["items"] if study["display_name"] == display_name)


def _changes_by_study(events: List[Dict], change: str) -> List[Tuple[str, Optional[str]]]:
    """(role, study id) of every added or removed grant in the events, sorted; one `oidc_sync`
    event is written per affected study."""
    return sorted(
        (entry["role"], str(event["study_id"]))
        for event in events
        for entry in event["details"][change]
    )


def _new_study() -> str:
    return req("api/study", method="post", b={"display_name": unique_name("resync-study")})["id"]


def _grants(user_id: str) -> Set[Tuple[str, Optional[str], str]]:
    """(role, study id, source) of the user's stored grants, read as admin."""
    return {
        (grant["role"], grant["study_id"], grant["source"])
        for grant in req("api/access/grants", q={"user_id": user_id})["items"]
    }


def _sync_events(user_id: str) -> List[Dict]:
    return list_audit_events(action="oidc_sync", target_user_id=uuid.UUID(user_id))


def _cookie_header(http_session: requests.Session) -> Dict[str, str]:
    """The session cookie as a header: the jar keeps it under a domain that `requests` does not
    send to the test host (same as `utils.req`)."""
    cookies = "; ".join(
        f"{name}={value}" for name, value in http_session.cookies.get_dict().items()
    )
    return {"Cookie": cookies}


def _get(http_session: requests.Session, path: str) -> requests.Response:
    return requests.get(
        f"{get_medlogserver_base_url()}/{path}", headers=_cookie_header(http_session), timeout=30
    )


def _login_with_groups(label: str, groups) -> Tuple[str, requests.Session, str]:
    """A fresh mock user in `groups`, logged in through a browser session; its sub, the
    session and the user id. Fails at once when the login sync of the groups is missing."""
    assert os.environ.get("OIDC_MOCK_SERVER_URL"), "OIDC mock server not running"
    sub = unique_name(label)
    _set_mock_groups(sub, groups)
    http_session = oidc_login_get_session(OIDC_TEST_PROVIDER_SLUG, sub)
    user_id = req("api/user/me", session=http_session)["id"]
    return sub, http_session, user_id


def test_session_renewal_applies_group_changes_from_the_identity_provider():
    mapped_study = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    sub, http_session, user_id = _login_with_groups("resync", [OIDC_TEST_INTERVIEWER_GROUP])
    assert ("interviewer", mapped_study, OIDC_SOURCE) in _grants(user_id)
    other_study = _new_study()
    holder = Actor(label="resync", user_id=uuid.UUID(user_id), token=None)
    grant_role_directly(holder, "viewer", study_id=uuid.UUID(other_study))
    grant_role_directly(
        holder, "viewer", study_id=uuid.UUID(other_study), source="oidc:other-provider"
    )
    [login_record] = _oidc_logins_of(user_id)
    last_oidc_login_at = req("api/user/me", session=http_session).get("last_oidc_login_at")
    events_before = len(_sync_events(user_id))

    # Leaving the group: the very request that renews the session has no access any more,
    # although the stored login still lists the group.
    _set_mock_groups(sub, ["unrelated-group"])
    _expire_login_of(http_session)
    assert _get(http_session, f"api/study/{mapped_study}/event").status_code == 404
    assert _grants(user_id) == {
        ("viewer", other_study, "manual"),
        ("viewer", other_study, "oidc:other-provider"),
    }
    # The interviewer group is mapped on two studies: one event for each.
    second_mapped_study = _study_id_by_display_name(OIDC_TEST_NONEXISTENT_STUDY_NAME)
    events = _sync_events(user_id)[events_before:]
    assert {(event["actor_kind"], event["source"]) for event in events} == {
        ("oidc_sync", OIDC_SOURCE)
    }
    assert {event["details"]["trigger"] for event in events} == {"token_refresh"}
    assert _changes_by_study(events, "removed") == sorted(
        [("interviewer", mapped_study), ("interviewer", second_mapped_study)]
    )
    assert _get(http_session, "api/user/me").status_code == 200

    # Back in the group: the next renewal gives the role again.
    _set_mock_groups(sub, [OIDC_TEST_INTERVIEWER_GROUP])
    _expire_login_of(http_session)
    assert _get(http_session, f"api/study/{mapped_study}/event").status_code == 200
    assert ("interviewer", mapped_study, OIDC_SOURCE) in _grants(user_id)

    # An empty list means no group: the role goes.
    _set_mock_groups(sub, [])
    _expire_login_of(http_session)
    assert _get(http_session, f"api/study/{mapped_study}/event").status_code == 404
    # Three renewals that changed rights, each on both mapped studies.
    assert len(_sync_events(user_id)) == events_before + 3 * 2

    # Renewals keep the login: same record, same creation time, no new login time.
    [renewed_login_record] = _oidc_logins_of(user_id)
    assert renewed_login_record.id == login_record.id
    assert renewed_login_record.created_at == login_record.created_at
    assert renewed_login_record.expires_at_epoch_time > 1
    assert req("api/user/me", session=http_session).get("last_oidc_login_at") == (
        last_oidc_login_at
    )


def test_session_renewal_without_a_usable_groups_claim_changes_no_rights():
    mapped_study = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    sub, http_session, user_id = _login_with_groups(
        "resync-no-claim", [OIDC_TEST_INTERVIEWER_GROUP]
    )
    grants_after_login = req("api/access/grants", q={"user_id": user_id})["items"]
    events_after_login = len(_sync_events(user_id))
    for userinfo_claims in (
        {},
        {"groups": None},
        {"groups": OIDC_TEST_INTERVIEWER_GROUP},
        {"groups": [OIDC_TEST_INTERVIEWER_GROUP, 42]},
    ):
        _set_mock_user(sub, userinfo_claims)
        _expire_login_of(http_session)
        response = _get(http_session, f"api/study/{mapped_study}/event")
        assert response.status_code == 200, (userinfo_claims, response.text)
        assert req("api/access/grants", q={"user_id": user_id})["items"] == grants_after_login
        assert len(_sync_events(user_id)) == events_after_login


def test_parallel_requests_after_expiry_renew_the_session_without_errors():
    mapped_study = _get_or_create_study(OIDC_TEST_STUDY_NAME)
    sub, http_session, user_id = _login_with_groups(
        "resync-parallel", [OIDC_TEST_INTERVIEWER_GROUP]
    )
    events_before = len(_sync_events(user_id))
    _set_mock_groups(sub, [OIDC_TEST_STUDY_ADMIN_GROUP])
    _expire_login_of(http_session)

    def request_access(_):
        return _get(http_session, "api/user/me/access").status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        status_codes = list(pool.map(request_access, range(8)))
    assert status_codes == [200] * 8
    assert _get(http_session, "api/user/me/access").status_code == 200
    provider_grants = {grant for grant in _grants(user_id) if grant[2] == OIDC_SOURCE}
    assert provider_grants == {("study_admin", mapped_study, OIDC_SOURCE)}
    new_events = _sync_events(user_id)[events_before:]
    # Each change is stored and recorded once, however many requests renewed at the same time.
    second_mapped_study = _study_id_by_display_name(OIDC_TEST_NONEXISTENT_STUDY_NAME)
    assert _changes_by_study(new_events, "added") == [("study_admin", mapped_study)]
    assert _changes_by_study(new_events, "removed") == sorted(
        [("interviewer", mapped_study), ("interviewer", second_mapped_study)]
    )
