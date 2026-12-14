"""Ownership rules for deleting interviews and intakes.

* `data.manage` deletes any interview (with its intakes) and any intake, at any time.
* `data.write` deletes
  * an own interview within `INTERVIEW_SELF_DELETE_WINDOW_HOURS` after it was entered, and only
    while it has no intakes,
  * intakes of own interviews. Whether the interview window applies here too is decided by
    `INTAKE_SELF_DELETE_FOLLOWS_INTERVIEW_WINDOW`.

Both helpers are pure. The caller passes the end of the self delete window.
"""

import datetime
from typing import Optional
import uuid

from fastapi import status

from medlogserver.access import errors
from medlogserver.access.capabilities import Capability
from medlogserver.access.errors import AccessDenied, DenialReason
from medlogserver.access.resolver import StudyAccess

# Deleting intakes of an own interview: no time window, as before the capability model.
# Set to True to apply the interview self delete window to intakes as well.
INTAKE_SELF_DELETE_FOLLOWS_INTERVIEW_WINDOW = False


def _naive_utc(value: datetime.datetime) -> datetime.datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(datetime.UTC).replace(tzinfo=None)


def _require_data_write(study_access: StudyAccess, study_name: Optional[str]) -> None:
    if Capability.DATA_WRITE in study_access.capabilities:
        return
    if (
        Capability.DATA_WRITE in study_access.suppressed_by_deactivation
        or Capability.DATA_MANAGE in study_access.suppressed_by_deactivation
    ):
        raise errors.study_deactivated(study_name)
    raise errors.missing_capability(Capability.DATA_WRITE, study_name)


def _who_can_still(capability: Capability = Capability.DATA_MANAGE) -> str:
    labels = errors.role_labels_providing(capability)
    if len(labels) > 1:
        return ", ".join(labels[:-1]) + " oder " + labels[-1]
    return "".join(labels)


def assert_can_delete_interview(
    study_access: StudyAccess,
    user_id: uuid.UUID,
    interviewer_user_id: uuid.UUID,
    self_delete_until: datetime.datetime,
    has_intakes: bool,
    now: datetime.datetime,
    creator_display_name: Optional[str] = None,
    study_name: Optional[str] = None,
) -> None:
    if Capability.DATA_MANAGE in study_access.capabilities:
        return
    _require_data_write(study_access, study_name)
    who = _who_can_still()
    if interviewer_user_id != user_id:
        creator = f" ({creator_display_name})" if creator_display_name else ""
        raise AccessDenied(
            detail=(
                "Löschen nicht möglich: Eigene Interviews kann nur die Person löschen, die "
                f"sie erfasst hat{creator}. {who} können jedes Interview löschen."
            ),
            reason=DenialReason.OWNERSHIP,
            roles_providing_it=errors.role_labels_providing(Capability.DATA_MANAGE),
        )
    if _naive_utc(now) >= _naive_utc(self_delete_until):
        raise AccessDenied(
            detail=(
                "Löschen nicht möglich: Das Zeitfenster für eigene Interviews ist am "
                f"{self_delete_until.strftime('%d.%m.%Y um %H:%M')} UTC abgelaufen. "
                f"{who} können es noch löschen."
            ),
            reason=DenialReason.WINDOW_EXPIRED,
            roles_providing_it=errors.role_labels_providing(Capability.DATA_MANAGE),
            window_ends_at=self_delete_until,
        )
    if has_intakes:
        raise AccessDenied(
            detail=(
                "Löschen nicht möglich: Das Interview hat noch Einnahmen. Erst die Einnahmen "
                f"löschen, oder {who} löschen das Interview samt Einnahmen."
            ),
            reason=DenialReason.HAS_INTAKES,
            status_code=status.HTTP_409_CONFLICT,
            roles_providing_it=errors.role_labels_providing(Capability.DATA_MANAGE),
        )


def assert_can_delete_intake(
    study_access: StudyAccess,
    user_id: uuid.UUID,
    interviewer_user_id: uuid.UUID,
    interview_self_delete_until: datetime.datetime,
    now: datetime.datetime,
    study_name: Optional[str] = None,
) -> None:
    if Capability.DATA_MANAGE in study_access.capabilities:
        return
    _require_data_write(study_access, study_name)
    who = _who_can_still()
    if interviewer_user_id != user_id:
        raise AccessDenied(
            detail=(
                "Löschen nicht möglich: Einnahmen kann nur die Person löschen, die das "
                f"Interview erfasst hat. {who} können jede Einnahme löschen."
            ),
            reason=DenialReason.OWNERSHIP,
            roles_providing_it=errors.role_labels_providing(Capability.DATA_MANAGE),
        )
    if INTAKE_SELF_DELETE_FOLLOWS_INTERVIEW_WINDOW and _naive_utc(now) >= _naive_utc(
        interview_self_delete_until
    ):
        raise AccessDenied(
            detail=(
                "Löschen nicht möglich: Das Zeitfenster für eigene Interviews ist am "
                f"{interview_self_delete_until.strftime('%d.%m.%Y um %H:%M')} UTC "
                f"abgelaufen. {who} können die Einnahme noch löschen."
            ),
            reason=DenialReason.WINDOW_EXPIRED,
            roles_providing_it=errors.role_labels_providing(Capability.DATA_MANAGE),
            window_ends_at=interview_self_delete_until,
        )
