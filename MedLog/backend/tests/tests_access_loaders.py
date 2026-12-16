"""Objects are only loaded through the study in the path.

An event, interview, intake or export job of study B, addressed through study A, answers 404
exactly like an object that does not exist. Runs against a throwaway database (`isolated_db`),
no live server.
"""

import asyncio
import datetime
import uuid

import pytest
from fastapi import HTTPException

from isolated_db import isolated_db  # noqa: F401
from medlogserver.access.loaders import (
    load_event_in_study,
    load_export_job_in_study,
    load_intake_in_study,
    load_interview_in_study,
)

pytestmark = pytest.mark.no_live_server


async def _seed(session):
    from medlogserver.model.event import Event
    from medlogserver.model.intake import Intake
    from medlogserver.model.interview import Interview
    from medlogserver.model.study import Study
    from medlogserver.model.user import User
    from medlogserver.model.worker_job import WorkerJob
    from medlogserver.worker.tasks import Tasks

    from medlogserver.model.drug_data.drug import DrugData
    from medlogserver.model.drug_data.drug_dataset_version import DrugDataSetVersion

    ids = {}
    user = User(id=uuid.uuid4(), user_name="loader-test-user")
    dataset = DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version="v1",
        dataset_source_name="Loader Test",
        is_custom_drugs_collection=False,
        current_active=True,
        import_status="done",
    )
    session.add_all([user, dataset])
    await session.commit()
    drug = DrugData(
        id=uuid.uuid4(), source_dataset_id=dataset.id, trade_name="Drug", is_custom_drug=False
    )
    session.add(drug)
    await session.commit()
    for name in ("A", "B"):
        study = Study(id=uuid.uuid4(), display_name=f"Loader Study {name}")
        session.add(study)
        await session.commit()
        event = Event(id=uuid.uuid4(), name=f"Visit {name}", study_id=study.id)
        session.add(event)
        await session.commit()
        interview = Interview(
            id=uuid.uuid4(),
            event_id=event.id,
            interviewer_user_id=user.id,
            proband_external_id=f"P{name}",
            interview_start_time_utc=datetime.datetime.now(datetime.UTC),
            proband_has_taken_meds=True,
        )
        session.add(interview)
        await session.commit()
        intake = Intake(
            id=uuid.uuid4(),
            interview_id=interview.id,
            drug_id=drug.id,
            consumed_meds_today="YES",
            is_activeingredient_equivalent_choice=False,
        )
        session.add(intake)
        export_job = WorkerJob(
            id=uuid.uuid4(),
            user_id=user.id,
            task_name=Tasks.EXPORT_STUDY_INTAKES.name,
            task_params={"study_id": str(study.id), "format_": "csv"},
            tags=["export", str(study.id)],
        )
        session.add(export_job)
        await session.commit()
        ids[name] = dict(
            study=study.id,
            event=event.id,
            interview=interview.id,
            intake=intake.id,
            export_job=export_job.id,
        )
    drug_job = WorkerJob(
        id=uuid.uuid4(),
        user_id=user.id,
        task_name=Tasks.DRUG_DATA_LOAD.name,
        task_params={},
        tags=["drug-loading"],
    )
    # a job that claims the study id in its params but is no export
    sneaky_job = WorkerJob(
        id=uuid.uuid4(),
        user_id=user.id,
        task_name=Tasks.DRUG_DATA_LOAD.name,
        task_params={"study_id": str(ids["A"]["study"])},
        tags=[],
    )
    session.add_all([drug_job, sneaky_job])
    await session.commit()
    ids["drug_job"] = drug_job.id
    ids["sneaky_job"] = sneaky_job.id
    return ids


def test_objects_load_only_through_their_own_study(isolated_db):
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            ids = await _seed(session)
        study_a, study_b = ids["A"], ids["B"]
        async with get_async_session_context() as session:
            from medlogserver.db.event import EventCRUD
            from medlogserver.db.intake import IntakeCRUD
            from medlogserver.db.interview import InterviewCRUD
            from medlogserver.db.worker_job import WorkerJobCRUD

            events, interviews = EventCRUD(session), InterviewCRUD(session)
            intakes, jobs = IntakeCRUD(session), WorkerJobCRUD(session)
            # own study: found
            assert (
                await load_event_in_study(events, study_a["study"], study_a["event"])
            ).id == study_a["event"]
            assert (
                await load_interview_in_study(interviews, study_a["study"], study_a["interview"])
            ).id == study_a["interview"]
            assert (
                await load_interview_in_study(
                    interviews, study_a["study"], study_a["interview"], event_id=study_a["event"]
                )
            ).id == study_a["interview"]
            assert (
                await load_intake_in_study(intakes, study_a["study"], study_a["intake"])
            ).id == study_a["intake"]
            assert (
                await load_intake_in_study(
                    intakes, study_a["study"], study_a["intake"], interview_id=study_a["interview"]
                )
            ).id == study_a["intake"]
            assert (
                await load_export_job_in_study(jobs, study_a["study"], study_a["export_job"])
            ).id == study_a["export_job"]

            not_found = [
                # objects of study B through study A
                load_event_in_study(events, study_a["study"], study_b["event"]),
                load_interview_in_study(interviews, study_a["study"], study_b["interview"]),
                load_intake_in_study(intakes, study_a["study"], study_b["intake"]),
                load_export_job_in_study(jobs, study_a["study"], study_b["export_job"]),
                # right study, wrong parent
                load_interview_in_study(
                    interviews, study_a["study"], study_a["interview"], event_id=study_b["event"]
                ),
                load_intake_in_study(
                    intakes, study_a["study"], study_a["intake"], interview_id=study_b["interview"]
                ),
                # worker jobs that are no export of this study
                load_export_job_in_study(jobs, study_a["study"], ids["drug_job"]),
                load_export_job_in_study(jobs, study_a["study"], ids["sneaky_job"]),
                # ids that do not exist
                load_event_in_study(events, study_a["study"], uuid.uuid4()),
                load_interview_in_study(interviews, study_a["study"], uuid.uuid4()),
                load_intake_in_study(intakes, study_a["study"], uuid.uuid4()),
                load_export_job_in_study(jobs, study_a["study"], uuid.uuid4()),
            ]
            for coro in not_found:
                with pytest.raises(HTTPException) as raised:
                    await coro
                assert raised.value.status_code == 404
                assert raised.value.detail.endswith(" gibt es in dieser Studie nicht.")

    asyncio.run(scenario())
