"""Every study gets a stable key, whichever code path creates it.

The key is a slug of the display name (umlauts transliterated, duplicates numbered) unless
given explicitly. It is part of the API and stays out of the export, so the export format
does not change. Runs against a throwaway database (`isolated_db`), no live server; the API
side is in `tests_study_key_api.py`.
"""

import asyncio
import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from isolated_db import isolated_db  # noqa: F401
from medlogserver.model.access_grant import AccessAuditEvent, AuditAction, AuditActorKind
from medlogserver.model.study import (
    Study,
    StudyApiRead,
    StudyCloneAPI,
    StudyCreate,
    StudyCreateAPI,
    StudyExport,
    StudyUpdate,
    study_key_base,
    unique_study_key,
)

pytestmark = pytest.mark.no_live_server


def creation_event() -> AccessAuditEvent:
    return AccessAuditEvent(actor_kind=AuditActorKind.SYSTEM, action=AuditAction.STUDY_CREATED)


SLUG_EXAMPLES = [
    (
        "Prädiabetes-Lebensstil-Interventions-Studie (PLIS)",
        "praediabetes-lebensstil-interventions-studie-plis",
    ),
    ("BARIA-DDZ-Studie", "baria-ddz-studie"),
    ("Größe Ünd Café", "groesse-uend-cafe"),
    ("   ", "study"),
    (None, "study"),
    ("x" * 200, "x" * 56),
]


@pytest.mark.parametrize("display_name, expected", SLUG_EXAMPLES)
def test_study_key_is_a_slug_of_the_display_name(display_name, expected):
    assert study_key_base(display_name) == expected


def test_study_key_gets_a_numeric_suffix_when_taken():
    assert unique_study_key("a", set()) == "a"
    assert unique_study_key("a", {"a"}) == "a-2"
    assert unique_study_key("a", {"a", "a-2", "a-3"}) == "a-4"


INVALID_KEYS = [
    "Mit Leerzeichen",
    "ABC",
    "umlaut-ä",
    "under_score",
    "",
    "x" * 65,
    "-anfang",
    "ende-",
    "a--b",
]
VALID_KEYS = ["abc", "a-1", "2026-studie", "x" * 64] + [expected for _, expected in SLUG_EXAMPLES]


def _key_bodies(key: str):
    yield StudyCreateAPI, {"display_name": "Studie", "key": key}
    yield StudyCloneAPI, {"display_name": "Studie", "key": key}
    yield StudyUpdate, {"key": key}


@pytest.mark.parametrize("key", INVALID_KEYS)
def test_study_key_must_be_a_slug(key):
    for model, body in _key_bodies(key):
        with pytest.raises(ValidationError):
            model(**body)


@pytest.mark.parametrize("key", VALID_KEYS)
def test_valid_study_keys_are_taken_unchanged(key):
    for model, body in _key_bodies(key):
        assert model(**body).key == key


def test_study_key_can_not_be_removed_by_patch():
    with pytest.raises(ValidationError):
        StudyUpdate(key=None)
    assert "key" not in StudyUpdate(display_name="Neu").model_fields_set


def test_study_key_is_in_the_api_but_not_in_the_export():
    from medlogserver.worker.tasks.export_layout import flatten_export_objects

    assert "key" in StudyApiRead.model_fields
    study = Study(id=uuid.uuid4(), display_name="Exportstudie", key="exportstudie")
    export = StudyExport(**study.model_dump())
    assert set(flatten_export_objects(export, "study")) == {
        "study_display_name",
        "study_proband_external_id_pattern",
        "study_id",
    }


def test_new_studies_get_unique_keys_on_every_insert_path(isolated_db):
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.study import StudyCRUD

    async def scenario():
        async with get_async_session_context() as session:
            crud = StudyCRUD(session)
            first = await crud.create(StudyCreate(display_name="Größe Studie"))
            second = await crud.create(StudyCreate(display_name="Groesse-Studie"))
            explicit = Study(id=uuid.uuid4(), display_name="Eigener Schlüssel", key="eigen")
            session.add(explicit)
            await session.commit()
            clone = await crud.clone(
                first, new_display_name="Größe Studie!", audit_event=creation_event()
            )
            # the path of the study API, the provisioning files and the OIDC auto-create
            with_audit_event = await crud.create_with_audit_event(
                StudyCreate(display_name="Größe-Studie?"), creation_event()
            )
            return first.key, second.key, explicit.key, clone.key, with_audit_event.key

    assert asyncio.run(scenario()) == (
        "groesse-studie",
        "groesse-studie-2",
        "eigen",
        "groesse-studie-3",
        "groesse-studie-4",
    )


def test_studies_added_in_one_flush_get_different_keys(isolated_db):
    from medlogserver.db._session import get_async_session_context

    async def scenario():
        async with get_async_session_context() as session:
            first = Study(id=uuid.uuid4(), display_name="Gleich")
            second = Study(id=uuid.uuid4(), display_name="Gleich!")
            session.add_all([first, second])
            await session.commit()
            return {first.key, second.key}

    assert asyncio.run(scenario()) == {"gleich", "gleich-2"}


def test_study_inserted_through_a_plain_session_gets_a_key_without_importing_the_study_crud(
    tmp_path,
):
    # A fresh interpreter: in this test process some other test module has long imported
    # db/study.py, which would hide a listener that only registers with that module.
    script = textwrap.dedent(
        """
        import sys
        from sqlmodel import Session, create_engine
        from medlogserver.model.study import Study
        import medlogserver.db._session  # noqa: F401

        assert "medlogserver.db.study" not in sys.modules, "db/study.py was imported"
        engine = create_engine(f"sqlite:///{sys.argv[1]}")
        Study.__table__.create(engine)
        with Session(engine) as session:
            study = Study(display_name="Größe Studie")
            session.add(study)
            session.commit()
            print(study.key)
        """
    )
    import medlogserver

    server_source_parent = str(Path(medlogserver.__file__).parent.parent)
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [server_source_parent, os.environ.get("PYTHONPATH")])
        ),
    }
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "study_key.sqlite")],
        capture_output=True,
        text=True,
        env=environment,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "groesse-studie"


@pytest.mark.parametrize(
    "case, expected_conflict",
    [
        ("taken_key", "key"),
        ("taken_name", "name"),
        ("clone_with_taken_key", "key"),
        ("clone_with_taken_name", "name"),
        ("rename_to_taken_key", "key"),
    ],
)
def test_key_collision_found_only_by_the_database_is_reported_as_a_key_conflict(
    isolated_db, case, expected_conflict
):
    """Without a check before the write, the failed write tells name and key apart."""
    from medlogserver.db._session import get_async_session_context
    from medlogserver.db.study import NameOrKeyConflict, StudyCRUD

    conflicts = NameOrKeyConflict(
        name_taken=HTTPException(status_code=409, detail="name"),
        key_taken=HTTPException(status_code=409, detail="key"),
    )

    async def scenario():
        async with get_async_session_context() as session:
            crud = StudyCRUD(session)
            existing = await crud.create(StudyCreate(display_name="Vorhanden", key="vorhanden"))
            other = await crud.create(StudyCreate(display_name="Andere", key="andere"))
            with pytest.raises(HTTPException) as conflict:
                if case == "taken_key":
                    await crud.create_with_audit_event(
                        StudyCreate(display_name="Neu", key="vorhanden"),
                        creation_event(),
                        conflicts,
                    )
                elif case == "taken_name":
                    await crud.create_with_audit_event(
                        StudyCreate(display_name="Vorhanden", key="neu"),
                        creation_event(),
                        conflicts,
                    )
                elif case == "clone_with_taken_key":
                    await crud.clone(
                        existing,
                        "Klon",
                        creation_event(),
                        new_key="vorhanden",
                        conflicts=conflicts,
                    )
                elif case == "clone_with_taken_name":
                    await crud.clone(
                        existing, "Andere", creation_event(), new_key="klon", conflicts=conflicts
                    )
                elif case == "rename_to_taken_key":
                    await crud.update_unless_name_or_key_taken(
                        other.id, StudyUpdate(key="vorhanden"), conflicts
                    )
            # the session is usable again after the rollback
            names = {study.display_name for study in await crud.list(show_deactivated=True)}
            stored_other = await crud.get(other.id, show_deactivated=True)
            return conflict.value.detail, names, stored_other.key

    detail, names, other_key = asyncio.run(scenario())
    assert detail == expected_conflict
    assert names == {"Vorhanden", "Andere"}
    assert other_key == "andere"
