"""Tests for finding drugs by their active substances (issue #421).

Importers declare which searchable `attrs_multi_ref` fields hold active
substances (`active_substance_field_names`). The search index keeps the LOV
display texts of these fields in a column of their own,
`search_substance_content`, instead of `search_index_content`. The search then
ranks in two tiers: drugs found through their name, codes or other searchable
fields come first, drugs found only through their substances come after them and
carry `matched_via_substance`. Custom drugs stay last overall, as before.

Substance terms only match at a word start, with `()[]-/,;:+` counting as word
separators, so "Estradiol" does not bring Ethinylestradiol and "ASS" does not
bring every "-1-Wasser" hydrate.

The drug names are public trade names, all IDs (molecule IDs, PZNs) are
invented. The index and search tests run against their own throwaway database on
SQLite (foreign keys off and on) and, on `--db=postgres` runs, on PostgreSQL.
"""

from typing import Dict, List, Optional, Tuple
import asyncio
import datetime
import importlib.util
from pathlib import Path
import uuid

import pytest
import sqlalchemy as sa
from sqlmodel import select

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.db.drug_data.drug_search import GenericSQLDrugSearchCache
from medlogserver.db.drug_data.drug_search.search_module_generic_sql import (
    GenericSQLDrugSearchEngine,
    normalize_substance_text,
)
from medlogserver.model.drug_data import DrugData, DrugDataSetVersion
from medlogserver.model.drug_data.drug_attr import (
    DrugVal,
    DrugValMultiRef,
    DrugValRef,
)
from medlogserver.model.drug_data.drug_attr_field_definition import (
    DrugAttrFieldDefinition,
)
from medlogserver.model.drug_data.drug_attr_field_lov_item import DrugAttrFieldLovItem
from medlogserver.model.drug_data.drug_code import DrugCode
from medlogserver.model.drug_data.drug_code_system import DrugCodeSystem
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.config import Config

# the shared throwaway database fixture
from isolated_db import isolated_db  # noqa: F401

config = Config()
# The dataset version lookups match on the configured importer's dataset name, so
# the seed has to speak whatever importer this test run is configured with.
IMPORTER = config.DRUG_IMPORTER_PLUGIN
DATASET_SOURCE_NAME = DRUG_IMPORTERS[IMPORTER]().dataset_name
BACKEND_DIR = Path(__file__).resolve().parent.parent
MIGRATION_FILE = (
    BACKEND_DIR
    / "medlogserver/db_migrations/versions/"
    "f8a9b0c1d2e3_add_search_substance_content_to_search_cache.py"
)

# searchable multi ref field declared as holding active substances
SUBSTANCE_FIELD = "s_subst"
# searchable multi ref field with other content (keywords and the like)
KEYWORD_FIELD = "s_kw"
# multi ref field that is not searchable at all (excipients and the like)
NOT_SEARCHABLE_FIELD = "n_mref"
CODE_SYSTEM = "PZN"

# Attributes the configured importer marks as mandatory on its drug API model.
# `search()` renders its hits through that model, so they must be there.
MANDATORY_ATTRS = {"amount": "1", "manufacturer": "Testhersteller"}
MANDATORY_REF_ATTRS = {"dispensingtype": "0"}

# substance LOV: invented molecule ID -> display
SUBSTANCES: Dict[str, str] = {
    "71001": "Dulaglutid",
    "71002": "Metformin hydrochlorid (Metformin)",
    "71003": "Sitagliptin phosphat-1-Wasser (Sitagliptin)",
    "71004": "Estradiol hemihydrat (Estradiol)",
    "71005": "Ethinylestradiol",
    "71006": "Levonorgestrel",
    "71007": "Amoxicillin-3-Wasser (Amoxicillin)",
    "71008": "Kalium clavulanat (Clavulansäure)",
    # a number the user could type for something else (a strength, say)
    "500": "Lidocain hydrochlorid-1-Wasser (Lidocain)",
}
# 40 substances of a herbal product, far more than 600 characters together
HERB_IDS = [str(72000 + i) for i in range(40)]
SUBSTANCES.update(
    {
        herb_id: f"Pflanzenextrakt{i:02d} trocken (Herba{i:02d})"
        for i, herb_id in enumerate(HERB_IDS)
    }
)
KEYWORDS: Dict[str, str] = {
    "k1": "Diabetes",
    "k2": "Begleitheft zur Metformin Therapie",
    "k3": "Traditionell angewendet zur Staerkung " * 20,
}
NOT_SEARCHABLE: Dict[str, str] = {"900": "Lactose-Monohydrat"}

TODAY = datetime.date.today()


class D:
    """One seeded drug."""

    def __init__(
        self,
        trade_name: str,
        substances: List[str] = (),
        keywords: List[str] = (),
        not_searchable: List[str] = (),
        custom: bool = False,
        market_exit_date: Optional[datetime.date] = None,
    ):
        self.trade_name = trade_name
        self.substances = list(substances)
        self.keywords = list(keywords)
        self.not_searchable = list(not_searchable)
        self.custom = custom
        self.market_exit_date = market_exit_date


DRUGS: Dict[str, D] = {
    "trulicity": D("Trulicity 1,5 mg Injektionslösung", ["71001"]),
    "metformin_lich": D("Metformin Lich 850 mg Filmtabletten", ["71002"]),
    "sitagliptin_metformin": D(
        "Sitagliptin/Metformin-ratiopharm 50 mg/850 mg", ["71003", "71002"]
    ),
    "glucophage_500": D("Glucophage 500 mg Filmtabletten", ["71002"]),
    "glucophage_850": D(
        "Glucophage 850 mg Filmtabletten",
        ["71002"],
        market_exit_date=TODAY - datetime.timedelta(days=30),
    ),
    "janumet": D("Janumet 50 mg/1000 mg Filmtabletten", ["71003", "71002"], ["k1"]),
    # found by "Metformin" only through a keyword, far back in its content
    "diabetes_tagebuch": D("Diabetes Tagebuch", keywords=["k2"]),
    "xylocitin": D("Xylocitin loc", ["500"]),
    "estrifam": D("Estrifam 2 mg Filmtabletten", ["71004"]),
    "microgynon": D("Microgynon 21", ["71005", "71006"], not_searchable=["900"]),
    "augmentan": D("Augmentan 875 mg/125 mg Filmtabletten", ["71007", "71008"]),
    "kraeuter": D("Kraeuterblut Tonikum", HERB_IDS, ["k3"]),
    "custom_metformin": D("Hausmischung Zuckerstoffwechsel", ["71002"], custom=True),
    # found by name, yet ranked after the listed substance-only hits
    "custom_metformin_by_name": D("Metformin Hausmischung", custom=True),
    # "500" early in the name: without the substance score it would outrank
    # Glucophage 500 for "Metformin 500"
    "ass_500": D("ASS 500 mg Tabletten"),
}


def _definitions() -> Dict[str, List]:
    """What the engine sees as the importer's field definitions."""

    def multi_ref(name: str, searchable: bool) -> DrugAttrFieldDefinition:
        return DrugAttrFieldDefinition(
            field_name=name,
            field_name_display=name,
            importer_name=IMPORTER,
            is_reference_list_field=True,
            is_multi_val_field=True,
            searchable=searchable,
        )

    return {
        "attrs": [],
        "attrs_multi": [],
        "attrs_ref": [],
        "attrs_multi_ref": [
            multi_ref(SUBSTANCE_FIELD, True),
            multi_ref(KEYWORD_FIELD, True),
            multi_ref(NOT_SEARCHABLE_FIELD, False),
        ],
        "codes": [
            DrugCodeSystem(
                id=CODE_SYSTEM,
                name="Pharmazentralnummer",
                country="Germany",
                importer_name=IMPORTER,
                searchable=True,
            )
        ],
    }


def _search_engine(
    substance_fields: Tuple[str, ...] = (SUBSTANCE_FIELD,),
) -> GenericSQLDrugSearchEngine:
    engine = GenericSQLDrugSearchEngine()
    engine._all_drug_attr_field_definitions = _definitions()
    engine._market_accessability_definition = None
    # the configured test importer (the dummy one) declares no substance fields
    engine._active_substance_field_names = substance_fields
    return engine


async def _seed(session) -> Dict[str, uuid.UUID]:
    """Seed DRUGS. Every foreign key is satisfied, parents are committed first."""
    active = DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version="v_substance_test",
        dataset_source_name=DATASET_SOURCE_NAME,
        is_custom_drugs_collection=False,
        current_active=True,
        import_status="done",
        import_start_datetime_utc=datetime.datetime.now(datetime.UTC),
    )
    custom = DrugDataSetVersion(
        id=uuid.uuid4(),
        dataset_version="custom",
        dataset_source_name=DATASET_SOURCE_NAME,
        is_custom_drugs_collection=True,
        current_active=False,
        import_status="done",
        import_start_datetime_utc=datetime.datetime.now(datetime.UTC),
    )
    session.add_all([active, custom])
    await session.commit()

    for name in MANDATORY_ATTRS:
        session.add(
            DrugAttrFieldDefinition(
                field_name=name,
                field_name_display=name,
                importer_name=IMPORTER,
                is_reference_list_field=False,
                is_multi_val_field=False,
            )
        )
    for name in MANDATORY_REF_ATTRS:
        session.add(
            DrugAttrFieldDefinition(
                field_name=name,
                field_name_display=name,
                importer_name=IMPORTER,
                is_reference_list_field=True,
                is_multi_val_field=False,
            )
        )
    session.add_all(_definitions()["attrs_multi_ref"])
    session.add(
        DrugCodeSystem(
            id=CODE_SYSTEM,
            name="Pharmazentralnummer",
            country="Germany",
            importer_name=IMPORTER,
        )
    )
    await session.commit()

    lovs = [
        (SUBSTANCE_FIELD, SUBSTANCES),
        (KEYWORD_FIELD, KEYWORDS),
        (NOT_SEARCHABLE_FIELD, NOT_SEARCHABLE),
        *[(name, {value: f"{name} {value}"}) for name, value in MANDATORY_REF_ATTRS.items()],
    ]
    for field_name, items in lovs:
        for value, display in items.items():
            session.add(
                DrugAttrFieldLovItem(
                    field_name=field_name,
                    importer_name=IMPORTER,
                    value=value,
                    display=display,
                    drug_dataset_version_fk=active.id,
                )
            )
    await session.commit()

    drug_ids: Dict[str, uuid.UUID] = {}
    for key, d in DRUGS.items():
        drug = DrugData(
            id=uuid.uuid4(),
            source_dataset_id=custom.id if d.custom else active.id,
            trade_name=d.trade_name,
            market_exit_date=d.market_exit_date,
            is_custom_drug=d.custom,
            custom_drug_notes=None,
        )
        session.add(drug)
        drug_ids[key] = drug.id
    await session.commit()

    # Custom drugs reference the LOV items of the active dataset version, like the
    # custom drug form does.
    common = dict(importer_name=IMPORTER, drug_dataset_version_fk=active.id)
    for position, (key, d) in enumerate(DRUGS.items()):
        drug_id = drug_ids[key]
        if not d.custom:
            # the API model of a listed drug needs these; PZNs avoid "500"
            session.add(
                DrugCode(
                    drug_id=drug_id,
                    code_system_id=CODE_SYSTEM,
                    code=str(80000000 + position),
                    **common,
                )
            )
            for field_name, value in MANDATORY_ATTRS.items():
                session.add(
                    DrugVal(drug_id=drug_id, field_name=field_name, value=value, **common)
                )
            for field_name, value in MANDATORY_REF_ATTRS.items():
                session.add(
                    DrugValRef(drug_id=drug_id, field_name=field_name, value=value, **common)
                )
        for field_name, values in (
            (SUBSTANCE_FIELD, d.substances),
            (KEYWORD_FIELD, d.keywords),
            (NOT_SEARCHABLE_FIELD, d.not_searchable),
        ):
            # inserted last to first, so only the index build's ORDER BY can put
            # them back in value_index order
            for value_index in reversed(range(len(values))):
                session.add(
                    DrugValMultiRef(
                        drug_id=drug_id,
                        field_name=field_name,
                        value=values[value_index],
                        value_index=value_index,
                        **common,
                    )
                )
    await session.commit()
    return drug_ids


async def _seed_and_build(engine: Optional[GenericSQLDrugSearchEngine] = None):
    from medlogserver.db._session import get_async_session_context

    async with get_async_session_context() as session:
        drug_ids = await _seed(session)
    await (engine or _search_engine()).build_index(force_rebuild=True)
    return drug_ids


class Hit:
    def __init__(self, key: str, score: float, via_substance: bool):
        self.key = key
        self.score = score
        self.via_substance = via_substance

    def __repr__(self):
        return f"Hit({self.key}, {self.score:.3f}, via_substance={self.via_substance})"


async def _search(
    engine: GenericSQLDrugSearchEngine,
    drug_ids: Dict[str, uuid.UUID],
    term: str,
    market_accessable: Optional[bool] = None,
) -> List[Hit]:
    from medlogserver.api.paginator import create_query_params_class

    result = await engine.search(
        search_term=term,
        market_accessable=market_accessable,
        pagination=create_query_params_class(DrugData)(),
    )
    by_id = {drug_id: key for key, drug_id in drug_ids.items()}
    assert result.total_count == len(result.items)
    return [
        Hit(by_id[item.drug_id], item.relevance_score, item.matched_via_substance)
        for item in result.items
    ]


def _keys(hits: List[Hit]) -> List[str]:
    return [hit.key for hit in hits]


def _hit(hits: List[Hit], key: str) -> Hit:
    found = [hit for hit in hits if hit.key == key]
    assert found, f"'{key}' not found in {hits}"
    return found[0]


def _assert_tiers_in_order(hits: List[Hit]):
    """Listed drugs: all name/code hits, then all substance-only hits. Custom last."""
    listed = [hit for hit in hits if not DRUGS[hit.key].custom]
    custom = [hit for hit in hits if DRUGS[hit.key].custom]
    assert hits == listed + custom, hits
    flags = [hit.via_substance for hit in listed]
    assert flags == sorted(flags), f"substance-only hit before a name hit: {hits}"


# ─────────────────────────────── search ──────────────────────────────────────


def test_substance_finds_drug_and_flags_it(isolated_db):
    async def scenario():
        drug_ids = await _seed_and_build()
        engine = _search_engine()
        for term in ("Dulaglutid", "dulaglutid", "DULAGLUTID"):
            hits = await _search(engine, drug_ids, term)
            assert _keys(hits) == ["trulicity"], (term, hits)
            assert hits[0].via_substance is True
        # found through its name: no flag
        hits = await _search(engine, drug_ids, "Trulicity")
        assert _keys(hits) == ["trulicity"]
        assert hits[0].via_substance is False

    asyncio.run(scenario())


def test_combination_drug_found_by_each_substance(isolated_db):
    async def scenario():
        drug_ids = await _seed_and_build()
        engine = _search_engine()
        for term in ("Sitagliptin", "Metformin"):
            assert _hit(await _search(engine, drug_ids, term), "janumet").via_substance
        for term in ("Amoxicillin", "Clavulansäure"):
            assert _hit(await _search(engine, drug_ids, term), "augmentan").via_substance

    asyncio.run(scenario())


def test_name_hits_rank_before_substance_only_hits(isolated_db):
    async def scenario():
        drug_ids = await _seed_and_build()
        engine = _search_engine()

        hits = await _search(engine, drug_ids, "metformin")
        _assert_tiers_in_order(hits)
        by_name = {"metformin_lich", "sitagliptin_metformin", "diabetes_tagebuch"}
        by_substance = {"glucophage_500", "glucophage_850", "janumet"}
        custom = {"custom_metformin", "custom_metformin_by_name"}
        assert set(_keys(hits)) == by_name | by_substance | custom
        assert {h.key for h in hits if not h.via_substance} == by_name | {
            "custom_metformin_by_name"
        }
        assert {h.key for h in hits if h.via_substance} == by_substance | {
            "custom_metformin"
        }
        # custom drugs come last, even the one found by name comes after the
        # listed substance-only hits
        assert set(_keys(hits)[-2:]) == custom
        assert hits[-1].key == "custom_metformin"
        # a drug whose first substance matches ranks before one where it is second
        assert _keys(hits).index("glucophage_500") < _keys(hits).index("janumet")

        # The tier wins over the score: Janumet matches both words through its
        # substances and scores higher than a drug with one weak keyword hit,
        # yet comes after it.
        hits = await _search(engine, drug_ids, "Metformin Sitagliptin")
        _assert_tiers_in_order(hits)
        tagebuch = _hit(hits, "diabetes_tagebuch")
        janumet = _hit(hits, "janumet")
        assert not tagebuch.via_substance and janumet.via_substance
        assert janumet.score > tagebuch.score
        assert hits.index(tagebuch) < hits.index(janumet)

    asyncio.run(scenario())


def test_substance_score_lifts_name_hits(isolated_db):
    """"Metformin 500": the name holds "500", the substances hold "Metformin"."""

    async def scenario():
        drug_ids = await _seed_and_build()
        hits = await _search(_search_engine(), drug_ids, "Metformin 500")
        _assert_tiers_in_order(hits)
        glucophage_500 = _hit(hits, "glucophage_500")
        glucophage_850 = _hit(hits, "glucophage_850")
        assert glucophage_500.via_substance is False
        assert glucophage_850.via_substance is True
        assert hits.index(glucophage_500) < hits.index(glucophage_850)
        # both are name hits for "500", only Glucophage also has Metformin
        ass_500 = _hit(hits, "ass_500")
        assert ass_500.via_substance is False
        assert hits.index(glucophage_500) < hits.index(ass_500)
        # "500" is Lidocain's molecule ID, which is not indexed
        assert "xylocitin" not in _keys(hits)

    asyncio.run(scenario())


def test_substances_match_at_word_start(isolated_db):
    async def scenario():
        drug_ids = await _seed_and_build()
        engine = _search_engine()

        hits = await _search(engine, drug_ids, "Estradiol")
        assert _keys(hits) == ["estrifam"]  # not Microgynon (Ethinylestradiol)

        hits = await _search(engine, drug_ids, "ASS")
        for key in ("janumet", "sitagliptin_metformin", "xylocitin"):
            assert key not in _keys(hits), f"'ASS' hit '-1-Wasser' of {key}"

        # separators inside a quoted term work like in the indexed text
        hits = await _search(engine, drug_ids, '"phosphat-1-Wasser"')
        assert set(_keys(hits)) == {"janumet", "sitagliptin_metformin"}
        assert all(hit.via_substance for hit in hits)

    asyncio.run(scenario())


def test_salt_found_by_base_name_in_brackets(isolated_db):
    async def scenario():
        drug_ids = await _seed_and_build()
        engine = _search_engine()
        hits = await _search(engine, drug_ids, "Lidocain")
        assert _keys(hits) == ["xylocitin"]
        assert hits[0].via_substance
        # "Kalium clavulanat (Clavulansäure)": only the base name has the term
        hits = await _search(engine, drug_ids, "Clavulansäure")
        assert _keys(hits) == ["augmentan"]

    asyncio.run(scenario())


def test_not_searchable_field_is_not_searched(isolated_db):
    async def scenario():
        drug_ids = await _seed_and_build()
        assert await _search(_search_engine(), drug_ids, "Lactose") == []

    asyncio.run(scenario())


def test_long_substance_list_is_searched_completely(isolated_db):
    """The main content is capped (512 characters on PostgreSQL), substances not."""

    async def scenario():
        drug_ids = await _seed_and_build()
        hits = await _search(_search_engine(), drug_ids, "Pflanzenextrakt39")
        assert _keys(hits) == ["kraeuter"]
        assert hits[0].via_substance

        from medlogserver.db._session import get_async_session_context

        async with get_async_session_context() as session:
            cache = (
                await session.exec(
                    select(GenericSQLDrugSearchCache).where(
                        GenericSQLDrugSearchCache.id == drug_ids["kraeuter"]
                    )
                )
            ).one()
        assert len(cache.search_substance_content) > 600
        # in value_index order, although the rows were inserted the other way round
        positions = [
            cache.search_substance_content.index(f" Pflanzenextrakt{i:02d} ")
            for i in range(len(HERB_IDS))
        ]
        assert positions == sorted(positions)

    asyncio.run(scenario())


def test_market_filter_applies_to_substance_only_hits(isolated_db):
    async def scenario():
        drug_ids = await _seed_and_build()
        engine = _search_engine()
        on_market = await _search(engine, drug_ids, "Metformin", market_accessable=True)
        assert "glucophage_850" not in _keys(on_market)
        assert _hit(on_market, "glucophage_500").via_substance

        off_market = await _search(engine, drug_ids, "Metformin", market_accessable=False)
        assert _keys(off_market) == ["glucophage_850"]
        assert off_market[0].via_substance

    asyncio.run(scenario())


def test_without_substance_data_search_is_unchanged(isolated_db):
    """With the column NULL (before the next release import) nothing changes."""

    async def scenario():
        from medlogserver.db._session import get_async_session_context

        drug_ids = await _seed_and_build()
        async with get_async_session_context() as session:
            await session.exec(
                sa.update(GenericSQLDrugSearchCache).values(search_substance_content=None)
            )
            await session.commit()

        with_substances = _search_engine()
        without_substances = _search_engine(substance_fields=())
        for term in ("Metformin", "Metformin 500", "Glucophage", "500", "Dulaglutid", "ab"):
            expected = await _search(without_substances, drug_ids, term)
            actual = await _search(with_substances, drug_ids, term)
            assert [(h.key, h.score) for h in actual] == [
                (h.key, h.score) for h in expected
            ], term
            assert not any(h.via_substance for h in actual + expected)

    asyncio.run(scenario())


# ──────────────────────────────── index ──────────────────────────────────────


def test_index_keeps_substances_in_their_own_column(isolated_db):
    async def scenario():
        from medlogserver.db._session import get_async_session_context

        drug_ids = await _seed_and_build()
        async with get_async_session_context() as session:
            rows = (await session.exec(select(GenericSQLDrugSearchCache))).all()
        cache = {row.id: row for row in rows}

        for key, d in DRUGS.items():
            row = cache[drug_ids[key]]
            # what follows the trade name (which may name a substance itself)
            other_content = row.search_index_content[len(d.trade_name) :]
            for value in d.substances:
                for word in normalize_substance_text(SUBSTANCES[value]).split():
                    if len(word) > 3:
                        assert word not in other_content, (key, word)
                # no molecule IDs either
                assert value not in other_content, (key, value)
            if not d.substances:
                assert row.search_substance_content is None, key

        janumet = cache[drug_ids["janumet"]]
        assert janumet.search_substance_content == (
            " Sitagliptin phosphat 1 Wasser  Sitagliptin  | Metformin hydrochlorid  Metformin "
        )
        # the other multi ref field stays in the main content
        assert "Diabetes" in janumet.search_index_content
        microgynon = cache[drug_ids["microgynon"]]
        assert microgynon.search_substance_content == " Ethinylestradiol | Levonorgestrel"
        assert "Lactose" not in microgynon.search_index_content

        # the single drug insert (custom drugs) fills the same columns
        engine = _search_engine()
        for key in ("janumet", "custom_metformin"):
            async with get_async_session_context() as session:
                drug = (
                    await session.exec(
                        select(DrugData).where(DrugData.id == drug_ids[key])
                    )
                ).one()
                single = await engine._drug_to_cache_obj(drug)
            bulk = cache[drug_ids[key]]
            assert single.search_substance_content == bulk.search_substance_content
            assert single.search_cache_codes == bulk.search_cache_codes
            assert single.is_custom_drug == bulk.is_custom_drug
            # both paths put the same words in, only in another order
            assert sorted(single.search_index_content.split()) == sorted(
                bulk.search_index_content.split()
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("is_pg", [False, True], ids=["sqlite", "postgres"])
def test_build_index_sql_substance_fields(is_pg):
    engine = GenericSQLDrugSearchEngine()
    common = dict(
        searchable_attrs=[],
        searchable_multi=[],
        searchable_ref=[],
        searchable_codes=[],
        is_pg=is_pg,
    )

    plain = engine._build_index_insert_sql(
        searchable_multi_ref=[KEYWORD_FIELD, SUBSTANCE_FIELD], **common
    )
    assert "ssub" not in plain
    # the column is always written, as NULL without substance fields
    assert "search_substance_content" in plain
    assert "    NULL,\n    d.is_custom_drug" in plain

    with_substances = engine._build_index_insert_sql(
        searchable_multi_ref=[KEYWORD_FIELD],
        substance_multi_ref=[SUBSTANCE_FIELD],
        **common,
    )
    smr = with_substances.split("smr AS (")[1].split("\n)")[0]
    assert f"'{KEYWORD_FIELD}'" in smr and SUBSTANCE_FIELD not in smr
    ssub = with_substances.split("ssub AS (")[1].split("\n)")[0]
    assert f"IN ('{SUBSTANCE_FIELD}')" in ssub
    # display only: an inner join, the value never makes it into the text
    assert "LEFT JOIN drug_attr_field_lov_item" not in ssub
    assert "dmrv.value ||" not in ssub
    assert "LEFT JOIN ssub ON ssub.drug_id = d.id" in with_substances
    if is_pg:
        assert "ORDER BY dmrv.field_name, dmrv.value_index" in ssub
    else:
        assert "ORDER BY dmrv.drug_id, dmrv.field_name, dmrv.value_index" in ssub


@pytest.mark.parametrize("importer_name", sorted(DRUG_IMPORTERS))
def test_declared_substance_fields_are_searchable_multi_ref(importer_name):
    importer_class = DRUG_IMPORTERS[importer_name]
    declared = importer_class.active_substance_field_names
    if not declared:
        return
    defs = asyncio.run(importer_class().get_all_attr_field_definitions())
    searchable_multi_ref = {
        d.field_name for d in defs["attrs_multi_ref"] if d.searchable
    }
    assert set(declared) <= searchable_multi_ref


def test_invalid_substance_declaration_is_ignored():
    """A wrong declaration must not take the search down."""
    engine = _search_engine(substance_fields=(SUBSTANCE_FIELD, NOT_SEARCHABLE_FIELD, "nope"))
    assert engine._substance_field_names(_definitions()) == [SUBSTANCE_FIELD]


# ─────────────────────────── migration f8a9b0c1d2e3 ─────────────────────────


def _run_migration(func_name: str, connection):
    from alembic.runtime.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location("mig_f8a9b0c1d2e3", MIGRATION_FILE)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    mig.op = Operations(MigrationContext.configure(connection))
    getattr(mig, func_name)()


def test_migration_adds_and_removes_substance_column(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'mig_substances.db'}")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE drug_search_generic_sql_cache ("
                "id CHAR(32) PRIMARY KEY, search_index_content VARCHAR NOT NULL, "
                "search_cache_codes VARCHAR NOT NULL, is_custom_drug BOOLEAN NOT NULL)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO drug_search_generic_sql_cache "
                "VALUES ('a', 'Trulicity', 'PZN:1', 0)"
            )
        )
    with engine.begin() as conn:
        _run_migration("upgrade", conn)
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT id, search_index_content, search_substance_content "
                "FROM drug_search_generic_sql_cache"
            )
        ).all()
    assert [tuple(r) for r in rows] == [("a", "Trulicity", None)]

    with engine.begin() as conn:
        _run_migration("downgrade", conn)
    with engine.connect() as conn:
        cols = [
            r[1]
            for r in conn.execute(sa.text("PRAGMA table_info(drug_search_generic_sql_cache)"))
        ]
        count = conn.execute(
            sa.text("SELECT COUNT(*) FROM drug_search_generic_sql_cache")
        ).scalar()
    assert "search_substance_content" not in cols
    assert count == 1
