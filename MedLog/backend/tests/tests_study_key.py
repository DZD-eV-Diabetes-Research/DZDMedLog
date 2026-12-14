"""Every study gets a stable key, whichever code path creates it.

The key is a slug of the display name (umlauts transliterated, duplicates numbered) and
stays out of the export, so the export format does not change. Runs against a throwaway
database (`isolated_db`), no live server.
"""

import asyncio
import uuid

import pytest

from isolated_db import isolated_db  # noqa: F401
from medlogserver.model.study import (
    Study,
    StudyApiRead,
    StudyCreate,
    StudyExport,
    study_key_base,
    unique_study_key,
)

pytestmark = pytest.mark.no_live_server


@pytest.mark.parametrize(
    "display_name, expected",
    [
        (
            "Prädiabetes-Lebensstil-Interventions-Studie (PLIS)",
            "praediabetes-lebensstil-interventions-studie-plis",
        ),
        ("BARIA-DDZ-Studie", "baria-ddz-studie"),
        ("Größe Ünd Café", "groesse-uend-cafe"),
        ("   ", "study"),
        (None, "study"),
        ("x" * 200, "x" * 56),
    ],
)
def test_study_key_is_a_slug_of_the_display_name(display_name, expected):
    assert study_key_base(display_name) == expected


def test_study_key_gets_a_numeric_suffix_when_taken():
    assert unique_study_key("a", set()) == "a"
    assert unique_study_key("a", {"a"}) == "a-2"
    assert unique_study_key("a", {"a", "a-2", "a-3"}) == "a-4"


def test_study_key_stays_out_of_the_export_and_the_api_read_model():
    assert "key" not in StudyExport.model_fields
    assert "key" not in StudyApiRead.model_fields
    assert "key" not in StudyCreate.model_fields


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
            clone = await crud.clone(first, new_display_name="Größe Studie!")
            return first.key, second.key, explicit.key, clone.key

    assert asyncio.run(scenario()) == (
        "groesse-studie",
        "groesse-studie-2",
        "eigen",
        "groesse-studie-3",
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
