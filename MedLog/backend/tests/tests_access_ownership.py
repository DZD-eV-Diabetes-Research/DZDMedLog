"""Ownership rules for deleting interviews and intakes, in-process."""

import datetime
import uuid

import pytest

from medlogserver.access import ownership
from medlogserver.access.capabilities import Capability
from medlogserver.access.errors import AccessDenied
from medlogserver.access.resolver import StudyAccess

pytestmark = pytest.mark.no_live_server

NOW = datetime.datetime(2026, 12, 14, 12, 0, 0)
CURRENT_USER = uuid.uuid4()
OTHER_USER = uuid.uuid4()
OPEN_WINDOW = NOW + datetime.timedelta(hours=1)
CLOSED_WINDOW = NOW - datetime.timedelta(hours=1)


def study(*capabilities, suppressed=()):
    return StudyAccess(
        study_id=uuid.uuid4(),
        deactivated=bool(suppressed),
        no_permissions=False,
        capabilities=frozenset(capabilities),
        suppressed_by_deactivation=frozenset(suppressed),
        roles=(),
    )


INTERVIEWER = study(Capability.STUDY_VIEW, Capability.DATA_READ, Capability.DATA_WRITE)
MANAGER = study(
    Capability.STUDY_VIEW, Capability.DATA_READ, Capability.DATA_WRITE, Capability.DATA_MANAGE
)
VIEWER = study(Capability.STUDY_VIEW, Capability.DATA_READ)


def delete_interview(
    access, owner=CURRENT_USER, until=OPEN_WINDOW, has_intakes=False, name=None, study_name=None
):
    ownership.assert_can_delete_interview(
        access,
        user_id=CURRENT_USER,
        interviewer_user_id=owner,
        self_delete_until=until,
        has_intakes=has_intakes,
        now=NOW,
        creator_display_name=name,
        study_name=study_name,
    )


def delete_intake(access, owner=CURRENT_USER, until=OPEN_WINDOW, study_name=None):
    ownership.assert_can_delete_intake(
        access,
        user_id=CURRENT_USER,
        interviewer_user_id=owner,
        interview_self_delete_until=until,
        now=NOW,
        study_name=study_name,
    )


def test_data_manage_deletes_any_interview_any_time():
    delete_interview(MANAGER, owner=OTHER_USER, until=CLOSED_WINDOW, has_intakes=True)


def test_interviewer_deletes_own_empty_interview_within_window():
    delete_interview(INTERVIEWER)


def test_interviewer_can_not_delete_interview_of_someone_else():
    with pytest.raises(AccessDenied) as raised:
        delete_interview(INTERVIEWER, owner=OTHER_USER, name="Clara")
    assert raised.value.reason == "ownership"
    assert raised.value.status_code == 403
    assert "Clara" in raised.value.detail
    assert raised.value.roles_providing_it == ["Studienleitung", "Administration"]


def test_interviewer_can_not_delete_own_interview_after_window():
    with pytest.raises(AccessDenied) as raised:
        delete_interview(INTERVIEWER, until=CLOSED_WINDOW)
    assert raised.value.reason == "window_expired"
    assert raised.value.window_ends_at == CLOSED_WINDOW
    assert "Studienleitung oder Administration" in raised.value.detail


def test_interviewer_can_not_delete_own_interview_with_intakes():
    with pytest.raises(AccessDenied) as raised:
        delete_interview(INTERVIEWER, has_intakes=True)
    assert raised.value.reason == "has_intakes"
    assert raised.value.status_code == 409


def test_window_is_checked_before_intakes():
    with pytest.raises(AccessDenied) as raised:
        delete_interview(INTERVIEWER, until=CLOSED_WINDOW, has_intakes=True)
    assert raised.value.reason == "window_expired"


def test_viewer_can_not_delete_own_interview():
    with pytest.raises(AccessDenied) as raised:
        delete_interview(VIEWER)
    assert raised.value.reason == "missing_capability"
    assert raised.value.missing_capability == Capability.DATA_WRITE


def test_deactivated_study_blocks_deleting_and_names_the_study():
    deactivated = study(
        Capability.STUDY_VIEW,
        Capability.DATA_READ,
        suppressed=(Capability.DATA_WRITE, Capability.DATA_MANAGE),
    )
    with pytest.raises(AccessDenied) as raised:
        delete_interview(deactivated, study_name="Alt")
    assert raised.value.reason == "study_deactivated"
    assert "„Alt“" in raised.value.detail
    assert raised.value.missing_capability is None
    with pytest.raises(AccessDenied) as raised:
        delete_intake(deactivated, study_name="Alt")
    assert raised.value.reason == "study_deactivated"
    assert "„Alt“" in raised.value.detail


def test_intake_of_own_interview_has_no_time_window():
    assert ownership.INTAKE_SELF_DELETE_FOLLOWS_INTERVIEW_WINDOW is False
    delete_intake(INTERVIEWER, until=CLOSED_WINDOW)


def test_interviewer_can_not_delete_intake_of_someone_elses_interview():
    with pytest.raises(AccessDenied) as raised:
        delete_intake(INTERVIEWER, owner=OTHER_USER)
    assert raised.value.reason == "ownership"
    delete_intake(MANAGER, owner=OTHER_USER, until=CLOSED_WINDOW)


def test_intake_self_delete_follows_interview_window_when_switched_on(monkeypatch):
    monkeypatch.setattr(ownership, "INTAKE_SELF_DELETE_FOLLOWS_INTERVIEW_WINDOW", True)
    with pytest.raises(AccessDenied) as raised:
        delete_intake(INTERVIEWER, until=CLOSED_WINDOW)
    assert raised.value.reason == "window_expired"
    delete_intake(INTERVIEWER, until=OPEN_WINDOW)
    delete_intake(MANAGER, owner=OTHER_USER, until=CLOSED_WINDOW)
