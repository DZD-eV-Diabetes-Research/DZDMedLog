from typing import List, Dict, Optional
import shlex
import traceback
import datetime
import uuid
from sqlmodel import Field, select, delete, SQLModel, desc
from sqlalchemy import case, func, literal, Float, text, bindparam, UUID as SA_UUID
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.expression import literal_column
from sqlalchemy.sql.operators import (
    is_not,
    is_,
    icontains_op,
    contains_op,
    istartswith_op,
    startswith_op,
    or_,
    and_,
)
import re


from medlogserver.utils import get_db_type, get_now_datetime
from medlogserver.db._session import get_async_session_context
from medlogserver.db.drug_data.drug_search._base import (
    MedLogDrugSearchEngineBase,
    MedLogSearchEngineResult,
)
from medlogserver.db._session import AsyncSession

from medlogserver.model.drug_data.drug_attr_field_definition import (
    DrugAttrFieldDefinition,
)
from medlogserver.model.drug_data.drug_dataset_version import DrugDataSetVersion
from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
from medlogserver.api.paginator import QueryParamsInterface, PaginatedResponse
from medlogserver.model.drug_data.drug import DrugData
from medlogserver.db.drug_data.drug import DrugCRUD
from medlogserver.model.drug_data.drug_attr import DrugValRef
from medlogserver.db.drug_data.drug_lov_values import DrugAttrFieldLovItemCRUD
from medlogserver.model.drug_data.api_drug_model_factory import drug_to_drugAPI_obj
from medlogserver.db.drug_data.importers import DRUG_IMPORTERS
from medlogserver.db.drug_data.importers._base import MarketAccessabilityDefinition
from medlogserver.config import Config
from medlogserver.log import get_logger
from medlogserver.model.drug_data.drug import DrugAttrTypeName

log = get_logger(modulename="DRUG_SEARCH_INDEX")
config = Config()
MAX_INDEXABLE_LENGTH = 4096
# distinguishes "not looked up yet" from "importer declares none"
_UNSET_MARKET_ACCESSABILITY = object()
if get_db_type(config.SQL_DATABASE_URL) == "postgres":
    # hotfix for https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/110
    MAX_INDEXABLE_LENGTH = 512


class GenericSQLDrugSearchState(SQLModel, table=True):
    __tablename__ = "drug_search_generic_sql_state"
    dummy_pk: int = Field(default=1, primary_key=True)
    index_build_up_in_process: bool = Field(default=False)
    index_build_started_at: Optional[datetime.datetime] = Field(default=None)
    last_index_build_at: Optional[datetime.datetime] = Field(default=None)
    last_index_build_based_on_drug_datasetversion_id: Optional[uuid.UUID] = Field(
        default=None, foreign_key="drug_dataset_version.id"
    )
    index_item_count: Optional[int] = Field(default=False)
    last_error: Optional[str] = Field(default=None)


class GenericSQLDrugSearchCache(SQLModel, table=True):
    __tablename__ = "drug_search_generic_sql_cache"
    __table_args__ = {
        "comment": "Aggregates and indexes drug attributtes for the current drug dataset, for faster search."
    }
    id: uuid.UUID = Field(
        primary_key=True,
        foreign_key="drug.id",
        description="one to one relation to a drug",
    )
    search_index_content: str = Field(
        index=True,
        description="All searchable fields and ref_fields (values and display) aggregated into one indexed string",
    )
    search_cache_codes: str = Field(
        index=True,
        description="All drug codes aggregated into one indexed string",
    )
    market_exit_date: Optional[datetime.date] = Field(default=None)
    market_accessable: Optional[bool] = Field(
        default=None,
        description=(
            "Whether the drug is still obtainable according to the importer's market "
            "status attribute. NULL when the importer has no such attribute or the "
            "drug carries no value for it; such drugs count as accessible."
        ),
    )
    is_custom_drug: bool = Field(default=False)


def _is_finished_and_active(dataset_version: DrugDataSetVersion) -> bool:
    """Only a completely imported and activated dataset version may back the index."""
    return (
        dataset_version.import_status == "done"
        and dataset_version.current_active is True
    )


class GenericSQLDrugSearchEngine(MedLogDrugSearchEngineBase):
    description: str = "'Build-in' search engine. Works with every SQL Database. Does not need any additional setup. Maybe perfoms poor concerning speed and result quality."

    def __init__(
        self,
        engine_config: Dict = None,
    ):
        self.drug_data_importer_class = DRUG_IMPORTERS[config.DRUG_IMPORTER_PLUGIN]
        self._market_accessability_definition = _UNSET_MARKET_ACCESSABILITY
        self.current_dataset_version: Optional[DrugDataSetVersion] = None
        self.custom_drugs_dataset_version: Optional[DrugDataSetVersion] = None
        self._all_drug_attr_field_definitions: (
            Dict[DrugAttrTypeName, List[DrugAttrFieldDefinition]] | None
        ) = None

    async def disable(self):
        """If we switch the search engine, we may need to tidy up some thing (e.g. Remove large indexed that are not needed anymore).
        # This func will be called on every MedLog boot for non-enabled search engines.
        """
        # todo: we may want to delete/remove the modules tables (GenericSQLDrugSearchCache, GenericSQLDrugSearchState) here. Will be cleaner but not neccessary.
        pass

    async def _get_current_dataset_version(self):
        if self.current_dataset_version is None:
            async with get_async_session_context() as session:
                async with DrugDataSetVersionCRUD.crud_context(
                    session=session
                ) as drug_dataset_crud:
                    drug_dataset_crud: DrugDataSetVersionCRUD = (
                        drug_dataset_crud  # typing hint help
                    )
                    self.current_dataset_version = (
                        await drug_dataset_crud.get_current_active()
                    )
        return self.current_dataset_version

    async def _get_custom_drugs_dataset_version(self):
        if self.custom_drugs_dataset_version is None:
            async with get_async_session_context() as session:
                async with DrugDataSetVersionCRUD.crud_context(
                    session=session
                ) as drug_dataset_crud:
                    drug_dataset_crud: DrugDataSetVersionCRUD = (
                        drug_dataset_crud  # typing hint help
                    )
                    self.custom_drugs_dataset_version = (
                        await drug_dataset_crud.get_custom()
                    )

        return self.custom_drugs_dataset_version

    async def build_index(self, force_rebuild: bool = False):
        # tables will be created with build in MedLog/backend/medlogserver/db/_init_db.py -> init_db() we do not need to take care here.
        target_drug_dataset_version = await self._get_current_dataset_version()
        if target_drug_dataset_version is None:
            log.info(
                "Skip build_index for 'GenericSQLDrugSearchEngine'-Engine: "
                "no active drug dataset version available yet (no drug data loaded)."
            )
            return
        if not _is_finished_and_active(target_drug_dataset_version):
            # `get_current_active()` only returns finished, activated versions. Keep
            # this guard anyway: an index built from a version whose import has not
            # finished would look "up to date" for good (issue #411).
            log.warning(
                "Skip build_index for 'GenericSQLDrugSearchEngine'-Engine: drug dataset "
                f"version '{target_drug_dataset_version.dataset_version}' is not finished "
                f"and active (import_status={target_drug_dataset_version.import_status}, "
                f"current_active={target_drug_dataset_version.current_active})."
            )
            return
        custom_drug_dataset_version = await self._get_custom_drugs_dataset_version()
        state = await self._get_state()
        if state.index_build_up_in_process:
            # A stale lock means the previous build process was killed (e.g. container restart)
            # without clearing index_build_up_in_process. Detect this by checking how long ago
            # the build started; if no timestamp exists the record predates this check and is stale.
            stale_lock_threshold_hours = 6
            now = get_now_datetime()
            is_stale = (
                state.index_build_started_at is None
                or (now - state.index_build_started_at).total_seconds()
                > stale_lock_threshold_hours * 3600
            )
            if is_stale:
                log.warning(
                    f"Stale index build lock detected (started_at={state.index_build_started_at}). "
                    "Previous build likely crashed or the container was restarted. "
                    "Resetting lock and rebuilding index."
                )
                state.index_build_up_in_process = False
                await self._save_state(state)
            else:
                log.warning(
                    "Cancel build_index for 'GenericSQLDrugSearchEngine'-Engine because build up is already in progress"
                )
                return
        if (
            state.last_index_build_based_on_drug_datasetversion_id
            == target_drug_dataset_version.id
            and not force_rebuild
        ):
            log.warning(
                "Skip build_index for 'GenericSQLDrugSearchEngine'-Engine because search index is up 2 date"
            )
            return

        state.index_build_up_in_process = True
        state.index_build_started_at = get_now_datetime()
        index_item_count = None
        await self._save_state(state)
        try:
            log.info("Build drug search index...")
            async with get_async_session_context() as session:
                await self._clear_cache(session=session)
                await session.flush()
                await self._build_index(session=session)
                # flush content, so we can count it.
                await session.flush()
                index_item_count = await self._count_cache_items(session=session)
                log.debug(f"Index build up index_item_count: {index_item_count}")
                await session.commit()
            log.info("...building drug search index done.")
        except Exception as err:
            log.error("Building index for 'GenericSQLDrugSearchEngine'-Engine failed")
            # ToDo. We need an extra session here. when there is an sql error the state read/write will be prevented
            state = await self._get_state()
            state.index_build_up_in_process = False
            state.index_build_started_at = None
            state.last_error = repr(traceback.format_exc())
            await self._save_state(state)
            raise err
        state = await self._get_state()
        state.index_build_up_in_process = False
        state.index_build_started_at = None
        state.last_index_build_at = get_now_datetime()
        state.last_index_build_based_on_drug_datasetversion_id = (
            target_drug_dataset_version.id
        )
        state.index_item_count = index_item_count
        state.last_error = None
        await self._save_state(state)

    async def _clear_cache(self, session: AsyncSession, skip_commit: bool = True):
        statement = delete(GenericSQLDrugSearchCache)
        await session.exec(statement)
        if not skip_commit:
            session.commit()

    async def _count_cache_items(self, session: AsyncSession) -> int:
        query = select(func.count(GenericSQLDrugSearchCache.id))
        results = await session.exec(statement=query)
        return results.first()

    async def _get_all_drug_attr_definitions_fields(
        self,
    ) -> Dict[
        DrugAttrTypeName,
        List[DrugAttrFieldDefinition],
    ]:
        if self._all_drug_attr_field_definitions is None:
            self._all_drug_attr_field_definitions = (
                await self.drug_data_importer_class().get_all_attr_field_definitions()
            )
        return self._all_drug_attr_field_definitions

    def _get_market_accessability_definition(
        self,
    ) -> Optional[MarketAccessabilityDefinition]:
        """How the active importer expresses market availability, if at all.

        None means the importer has no market status attribute, so availability is
        judged by `market_exit_date` alone.
        """
        if self._market_accessability_definition is _UNSET_MARKET_ACCESSABILITY:
            self._market_accessability_definition = (
                self.drug_data_importer_class().market_accessability
            )
        return self._market_accessability_definition

    def remove_trademark_symbols(self, text: str) -> str:
        """
        Remove trademark, registered trademark, copyright, and similar symbols from text.

        Args:
            text (str): Input text containing trademark symbols

        Returns:
            str: Text with trademark symbols removed
        """
        # Define patterns to remove
        symbols = [
            "®",  # Registered trademark
            "™",  # Trademark
            "℠",  # Service mark
            "©",  # Copyright
            "℗",  # Sound recording copyright
            "℅",  # Care of (sometimes used)
            "№",  # Number sign (sometimes used in product names)
        ]

        # Create regex pattern from symbols
        pattern = "|".join(re.escape(symbol) for symbol in symbols)

        # Remove the symbols
        return re.sub(pattern, "", text)

    async def _build_index(
        self, session: AsyncSession, skip_commit: bool = True, batch_size: int = 100000
    ):
        target_drug_dataset_version = await self._get_current_dataset_version()
        custom_drugs_dataset = await self._get_custom_drugs_dataset_version()
        if custom_drugs_dataset is None:
            raise ValueError(
                "Something went wrong. There is no custom drug dataset registered. This should not happen."
            )
        log.debug(
            f"INDEX BUILD UP target_drug_dataset_version: {target_drug_dataset_version.id} {type(target_drug_dataset_version.id)}"
        )
        log.debug(
            f"INDEX BUILD UP custom_drugs_dataset: {custom_drugs_dataset.id} {type(custom_drugs_dataset.id)}"
        )

        drug_count_query = (
            select(func.count())
            .select_from(DrugData)
            .where(
                or_(
                    DrugData.source_dataset_id == target_drug_dataset_version.id,
                    DrugData.source_dataset_id == custom_drugs_dataset.id,
                )
            )
        )
        results = await session.exec(statement=drug_count_query)
        total_drug_count = results.first()
        log.info(
            f"[INDEX BUILD UP] Start building index for {total_drug_count} drug db entries."
        )

        all_defs = await self._get_all_drug_attr_definitions_fields()
        searchable_attrs = [f.field_name for f in all_defs.get("attrs", []) if f.searchable]
        searchable_multi = [f.field_name for f in all_defs.get("attrs_multi", []) if f.searchable]
        searchable_ref = [f.field_name for f in all_defs.get("attrs_ref", []) if f.searchable]
        searchable_multi_ref = [f.field_name for f in all_defs.get("attrs_multi_ref", []) if f.searchable]
        searchable_codes = [c.id for c in all_defs.get("codes", []) if c.searchable]

        is_pg = get_db_type(config.SQL_DATABASE_URL) == "postgres"
        sql = self._build_index_insert_sql(
            searchable_attrs=searchable_attrs,
            searchable_multi=searchable_multi,
            searchable_ref=searchable_ref,
            searchable_multi_ref=searchable_multi_ref,
            searchable_codes=searchable_codes,
            is_pg=is_pg,
            market_accessability=self._get_market_accessability_definition(),
        )
        log.debug("[INDEX BUILD UP] Running INSERT...SELECT aggregation in database...")
        await session.execute(
            text(sql).bindparams(
                bindparam("version_id", type_=SA_UUID()),
                bindparam("custom_id", type_=SA_UUID()),
            ),
            {
                "version_id": target_drug_dataset_version.id,
                "custom_id": custom_drugs_dataset.id,
            },
        )
        log.info("[INDEX BUILD UP] Aggregation complete.")

    def _build_index_insert_sql(
        self,
        searchable_attrs: List[str],
        searchable_multi: List[str],
        searchable_ref: List[str],
        searchable_multi_ref: List[str],
        searchable_codes: List[str],
        is_pg: bool,
        market_accessability: Optional[MarketAccessabilityDefinition] = None,
    ) -> str:
        """Build an INSERT...SELECT that populates the search cache entirely in SQL.

        Uses CTEs to aggregate each attribute category, then joins them all onto the
        drug table in one pass. No data ever leaves the database server.
        """

        def _quoted_names(names: List[str]) -> str:
            return ", ".join("'" + n + "'" for n in names)

        def _agg(col_expr: str, sep: str = "' '") -> str:
            if is_pg:
                return "STRING_AGG(" + col_expr + ", " + sep + ")"
            return "GROUP_CONCAT(" + col_expr + ", " + sep + ")"

        ctes: List[str] = [
            "filtered_drugs AS (\n"
            "    SELECT id FROM drug WHERE source_dataset_id IN (:version_id, :custom_id)\n"
            ")"
        ]
        joins: List[str] = []
        content_parts: List[str] = ["COALESCE(d.trade_name, '')"]

        if searchable_attrs:
            names = _quoted_names(searchable_attrs)
            agg = _agg("value")
            ctes.append(
                "sa AS (\n"
                "    SELECT drug_id, " + agg + " AS agg_val\n"
                "    FROM drug_attr_val\n"
                "    WHERE drug_id IN (SELECT id FROM filtered_drugs)\n"
                "      AND field_name IN (" + names + ")\n"
                "    GROUP BY drug_id\n"
                ")"
            )
            joins.append("LEFT JOIN sa ON sa.drug_id = d.id")
            content_parts.append("COALESCE(' ' || sa.agg_val, '')")

        if searchable_multi:
            names = _quoted_names(searchable_multi)
            agg = _agg("value")
            ctes.append(
                "sm AS (\n"
                "    SELECT drug_id, " + agg + " AS agg_val\n"
                "    FROM drug_attr_multi_val\n"
                "    WHERE drug_id IN (SELECT id FROM filtered_drugs)\n"
                "      AND field_name IN (" + names + ")\n"
                "    GROUP BY drug_id\n"
                ")"
            )
            joins.append("LEFT JOIN sm ON sm.drug_id = d.id")
            content_parts.append("COALESCE(' ' || sm.agg_val, '')")

        if searchable_ref:
            names = _quoted_names(searchable_ref)
            # value + optional LOV display; LEFT JOIN so missing LOV still yields value
            ref_col = "drv.value || COALESCE(' ' || lov.display, '')"
            agg = _agg(ref_col)
            ctes.append(
                "sra AS (\n"
                "    SELECT drv.drug_id,\n"
                "           " + agg + " AS agg_val\n"
                "    FROM drug_attr_ref_val drv\n"
                "    LEFT JOIN drug_attr_field_lov_item lov\n"
                "           ON lov.field_name = drv.field_name\n"
                "          AND lov.value = drv.value\n"
                "          AND lov.importer_name = drv.importer_name\n"
                "          AND lov.drug_dataset_version_fk = drv.drug_dataset_version_fk\n"
                "    WHERE drv.drug_id IN (SELECT id FROM filtered_drugs)\n"
                "      AND drv.field_name IN (" + names + ")\n"
                "    GROUP BY drv.drug_id\n"
                ")"
            )
            joins.append("LEFT JOIN sra ON sra.drug_id = d.id")
            content_parts.append("COALESCE(' ' || sra.agg_val, '')")

        if searchable_multi_ref:
            names = _quoted_names(searchable_multi_ref)
            mref_col = "dmrv.value || COALESCE(' ' || lov.display, '')"
            agg = _agg(mref_col)
            ctes.append(
                "smr AS (\n"
                "    SELECT dmrv.drug_id,\n"
                "           " + agg + " AS agg_val\n"
                "    FROM drug_attr_multi_ref_val dmrv\n"
                "    LEFT JOIN drug_attr_field_lov_item lov\n"
                "           ON lov.field_name = dmrv.field_name\n"
                "          AND lov.value = dmrv.value\n"
                "          AND lov.importer_name = dmrv.importer_name\n"
                "          AND lov.drug_dataset_version_fk = dmrv.drug_dataset_version_fk\n"
                "    WHERE dmrv.drug_id IN (SELECT id FROM filtered_drugs)\n"
                "      AND dmrv.field_name IN (" + names + ")\n"
                "    GROUP BY dmrv.drug_id\n"
                ")"
            )
            joins.append("LEFT JOIN smr ON smr.drug_id = d.id")
            content_parts.append("COALESCE(' ' || smr.agg_val, '')")

        # Market availability: some sources flag "no longer distributed" through a
        # reference attribute instead of an exit date (issue #360). Resolve it here
        # so the search filter stays a plain column lookup.
        market_accessable_expr = "NULL"
        if market_accessability is not None:
            accessable_values = _quoted_names(market_accessability.accessable_values)
            ctes.append(
                "ma AS (\n"
                "    SELECT drug_id, value\n"
                "    FROM drug_attr_ref_val\n"
                "    WHERE drug_id IN (SELECT id FROM filtered_drugs)\n"
                "      AND field_name = '" + market_accessability.field_name + "'\n"
                ")"
            )
            joins.append("LEFT JOIN ma ON ma.drug_id = d.id")
            # No row or no value (custom drugs, other importers) stays NULL, which
            # the search filter reads as "accessible" — same behaviour as before.
            market_accessable_expr = (
                "CASE WHEN ma.value IS NULL THEN NULL\n"
                "         WHEN ma.value IN (" + accessable_values + ") THEN TRUE\n"
                "         ELSE FALSE END"
            )

        # Searchable codes contribute to search_index_content (value only) and
        # search_cache_codes (system:code)
        codes_expr = "''"
        if searchable_codes:
            names = _quoted_names(searchable_codes)
            agg_codes_content = _agg("code")
            agg_codes = _agg("code_system_id || ':' || code", sep="'|'")
            ctes.append(
                "ac AS (\n"
                "    SELECT drug_id,\n"
                "           " + agg_codes_content + " AS agg_codes_content,\n"
                "           " + agg_codes + " AS agg_codes\n"
                "    FROM drug_code\n"
                "    WHERE drug_id IN (SELECT id FROM filtered_drugs)\n"
                "      AND code_system_id IN (" + names + ")\n"
                "    GROUP BY drug_id\n"
                ")"
            )
            joins.append("LEFT JOIN ac ON ac.drug_id = d.id")
            content_parts.append("COALESCE(' ' || ac.agg_codes_content, '')")
            codes_expr = "COALESCE(ac.agg_codes, '')"

        raw_content = " || ".join(content_parts)
        if is_pg:
            # REGEXP_REPLACE strips trademark symbols; LEFT caps to the indexable limit
            content_expr = (
                "LEFT(REGEXP_REPLACE("
                + raw_content
                + ", '[®™℠©℗℅№]', '', 'g'), "
                + str(MAX_INDEXABLE_LENGTH)
                + ")"
            )
        else:
            content_expr = "SUBSTR(" + raw_content + ", 1, " + str(MAX_INDEXABLE_LENGTH) + ")"

        ctes_sql = ",\n".join(ctes)
        joins_sql = "\n    ".join(joins)

        return (
            "INSERT INTO drug_search_generic_sql_cache\n"
            "    (id, search_index_content, search_cache_codes, market_exit_date,\n"
            "     market_accessable, is_custom_drug)\n"
            "WITH " + ctes_sql + "\n"
            "SELECT\n"
            "    d.id,\n"
            "    " + content_expr + ",\n"
            "    " + codes_expr + ",\n"
            "    d.market_exit_date,\n"
            "    " + market_accessable_expr + ",\n"
            "    d.is_custom_drug\n"
            "FROM drug d\n"
            "JOIN filtered_drugs fd ON fd.id = d.id\n"
            "    " + joins_sql + "\n"
        )

    async def _drug_to_cache_obj(self, drug: DrugData) -> GenericSQLDrugSearchCache:
        drug_attr_field_defs_all = await self._get_all_drug_attr_definitions_fields()
        searchable_drug_fields_names_by_type: Dict[
            DrugAttrTypeName,
            List[str],
        ] = {}
        for attr_type_name, field_defintions in drug_attr_field_defs_all.items():
            if attr_type_name == "codes":
                # Drug Codes are handled extra.
                continue
            if attr_type_name not in searchable_drug_fields_names_by_type:
                searchable_drug_fields_names_by_type[attr_type_name] = []
            searchable_drug_fields_names_by_type[attr_type_name] = [
                dd.field_name for dd in field_defintions if dd.searchable == True
            ]
        searchable_code_system_ids = [
            c.id for c in drug_attr_field_defs_all.get("codes", []) if c.searchable
        ]
        searchable_codes = [
            c for c in drug.codes if c.code_system_id in searchable_code_system_ids
        ]
        field_values_aggregated = drug.trade_name
        for attr in drug.attrs:
            if (
                attr.field_name in searchable_drug_fields_names_by_type["attrs"]
                and attr.value is not None
            ):
                field_values_aggregated += f" {attr.value}"
        for attr_multi in drug.attrs_multi:
            if (
                attr_multi.field_name
                in searchable_drug_fields_names_by_type["attrs_multi"]
                and attr_multi.value is not None
            ):
                field_values_aggregated += f" {attr_multi.value}"
        for attr_ref in drug.attrs_ref:
            if (
                attr_ref.field_name in searchable_drug_fields_names_by_type["attrs_ref"]
                and attr_ref.value is not None
            ):
                lov_item = None
                if attr_ref.lov_item is None:
                    async with get_async_session_context() as session:
                        async with DrugAttrFieldLovItemCRUD.crud_context(
                            session
                        ) as drug_attr_lov_crud:
                            lov_item = await drug_attr_lov_crud.get(
                                field_name=attr_ref.field_name,
                                value=attr_ref.value,
                            )
                else:
                    lov_item = attr_ref.lov_item
                # like the bulk index build: the value counts even without a LOV item
                field_values_aggregated += f" {attr_ref.value}"
                if lov_item:
                    field_values_aggregated += f" {lov_item.display}"

        for code in searchable_codes:
            field_values_aggregated += f" {code.code}"

        for attr_multi_ref in drug.attrs_multi_ref:
            # log.debug(f"attr_multi_ref {attr_multi_ref}")
            # log.debug(f"attr_multi_ref.lov_item {attr_multi_ref.lov_item}")
            if (
                attr_multi_ref.field_name
                in searchable_drug_fields_names_by_type["attrs_multi_ref"]
                and attr_multi_ref.value is not None
            ):
                lov_item = attr_multi_ref.lov_item
                if attr_multi_ref.lov_item is None:
                    async with get_async_session_context() as session:
                        async with DrugAttrFieldLovItemCRUD.crud_context(
                            session
                        ) as drug_attr_lov_crud:
                            lov_item = await drug_attr_lov_crud.get(
                                field_name=attr_multi_ref.field_name,
                                value=attr_multi_ref.value,
                            )

                field_values_aggregated += f" {attr_multi_ref.value}"
                if lov_item:
                    field_values_aggregated += f" {lov_item.display}"
        field_values_aggregated = (
            field_values_aggregated[:MAX_INDEXABLE_LENGTH]
            if field_values_aggregated
            else ""
        )
        return GenericSQLDrugSearchCache(
            id=drug.id,
            search_index_content=self.remove_trademark_symbols(field_values_aggregated),
            search_cache_codes="|".join(
                [f"{c.code_system_id}:{c.code}" for c in searchable_codes]
            ),
            market_exit_date=drug.market_exit_date,
            market_accessable=self._drug_market_accessable(drug),
            is_custom_drug=drug.is_custom_drug,
        )

    def _drug_market_accessable(self, drug: DrugData) -> Optional[bool]:
        """Mirror of the index build's market status resolution for a single drug.

        Returns None when the importer declares no market status attribute or the
        drug carries no value for it. Such drugs count as accessible, which is what
        keeps custom drugs findable under the "currently on the market" filter.
        """
        market_accessability = self._get_market_accessability_definition()
        if market_accessability is None:
            return None
        for attr_ref in drug.attrs_ref:
            if attr_ref.field_name == market_accessability.field_name:
                if attr_ref.value is None:
                    return None
                return str(attr_ref.value) in market_accessability.accessable_values
        return None

    async def index_ready(self) -> bool:
        state = await self._get_state()
        if state.index_build_up_in_process or state.last_index_build_at is None:
            return False
        # After a drug dataset update the new dataset is active before the index is
        # rebuilt. Until then the index still lists drugs of the old dataset, which the
        # search result lookup filters out, so the result would not match its
        # `total_count` (issue #364). Treat such an outdated index as not ready.
        current_dataset_version = await self._get_current_dataset_version()
        return (
            current_dataset_version is not None
            and _is_finished_and_active(current_dataset_version)
            and state.last_index_build_based_on_drug_datasetversion_id
            == current_dataset_version.id
        )

    async def insert_drug_to_index(self, drug: DrugData):
        """Adhoc insert a single drug into the index. this is needed for user defined custom drugs.

        Args:
            drug (Drug): _description_
        """
        cache_entry = await self._drug_to_cache_obj(drug)
        async with get_async_session_context() as session:
            session.add(cache_entry)
            await session.commit()

    async def total_item_count(self) -> int:
        # count of all items that are in the index.
        state = await self._get_state()
        return state.index_item_count

    def _scoring_token_position(
        self,
        search_term_tokens: List[str],
        content_column: ColumnElement,
        max_bonus: float = 0.5,
    ) -> ColumnElement:
        """
        Gives bonus points based on how early tokens appear in the result.

        Uses INSTR() or POSITION() to find position, then applies inverse scaling:
        - Token at position 1-10: higher bonus
        - Token at position 50+: lower bonus

        Formula: max_bonus / (1 + position/scale_factor)

        Args:
            search_term_tokens: List of search tokens
            content_column: The database column to search in
            max_bonus: Maximum bonus points per token (default 0.5)

        Returns:
            SQLAlchemy expression for position-based score
        """
        if len(search_term_tokens) == 0:
            return literal(0)

        result: ColumnElement = literal(0.0)
        scale_factor: float = 20.0  # Adjust to control how quickly score drops off
        for search_token in search_term_tokens:
            # Find position of token (case-insensitive)
            # INSTR returns position (1-indexed), or 0 if not found
            if get_db_type(config.SQL_DATABASE_URL) != "postgres":
                position = func.instr(func.lower(search_token.lower(), content_column))
            else:
                position = func.strpos(func.lower(search_token.lower(), content_column))

            # Calculate position score: max_bonus / (1 + position/scale_factor)
            # This creates a decay curve: closer to start = higher score
            # Position 1: max_bonus / (1 + 1/20) = max_bonus * 0.95
            # Position 20: max_bonus / (1 + 20/20) = max_bonus * 0.5
            # Position 100: max_bonus / (1 + 100/20) = max_bonus * 0.17

            position_score = case(
                (
                    position > 0,
                    literal(max_bonus)
                    / (
                        literal(1.0)
                        + (
                            func.cast(position, literal_column("FLOAT"))
                            / literal(scale_factor)
                        )
                    ),
                ),
                else_=0.0,
            )

            result = result + position_score

        return result

    def _scoring_token_appearance(
        self, search_term_token: str, content_column: ColumnElement
    ):
        pass

    async def search(
        self,
        search_term: str = None,
        market_accessable: Optional[bool] = None,
        pagination: Optional[QueryParamsInterface] = None,
        filter_ref_vals: Dict[str, int | str | bool] | None = None,
    ) -> PaginatedResponse[MedLogSearchEngineResult]:
        # clean empty string filters
        log.debug(
            f"filter_ref_vals in module {type(filter_ref_vals)} {filter_ref_vals}"
        )
        if filter_ref_vals is None:
            filter_ref_vals = {}
        filter_ref_vals = {
            k: v for k, v in filter_ref_vals.items() if v != "" and v is not None
        }
        # normalize quotes
        search_term = (
            search_term.replace("'", '"')
            .replace("`", '"')
            .replace("´", '"')
            .replace("„", '"')
            .replace("“", '"')
            .replace("‘", '"')
        )
        try:
            search_term_tokens = shlex.split(search_term)
        except ValueError:
            # Unbalanced quotes, fixing
            # ValueError("No closing quotation")
            # auto-close the last quote type being used
            if search_term.count('"') % 2 != 0:
                search_term += '"'
            search_term_tokens = shlex.split(search_term)
        search_term_tokens = [token for token in search_term_tokens if len(token) > 2]
        log.debug(f"search_term_tokens: {search_term_tokens}")
        # if a name starts with the exact search term we add 1.2 to the score
        # if the drug contains the whole search term cohesive it adds 1.1 to the search score.
        # if it also matches the case it adds 1.0 to the score
        score_cases = case(
            (
                startswith_op(  # starts with case-sensitive
                    GenericSQLDrugSearchCache.search_index_content,
                    search_term.replace('"', ""),
                ),
                2.3,
            ),
            (
                istartswith_op(  # starts with non-case-sensitive
                    GenericSQLDrugSearchCache.search_index_content,
                    search_term.replace('"', ""),
                ),
                2.2,
            ),
            (
                contains_op(
                    GenericSQLDrugSearchCache.search_index_content,
                    search_term.replace('"', ""),
                ),
                1.1,
            ),
            (
                icontains_op(
                    GenericSQLDrugSearchCache.search_index_content,
                    search_term.replace('"', ""),
                ),
                1,
            ),
            else_=0,
        )

        # Sum all positions
        position_sum: ColumnElement = literal(0.0)
        matched_count: ColumnElement = literal(0)

        for token_pos, search_token in enumerate(search_term_tokens):
            # if a drug contains one search token is add 0.1 to the score
            # if matches the case it add 0.2 to the score
            # if search_term == search_token:
            #    continue
            # first token (pos 0) gets the heighest weight of 1
            token_input_position_weight = max(0.2, 1.0 - (token_pos * 0.15))

            log.debug(f"token: {search_token}")
            score_cases = score_cases.op("+")(
                case(
                    (
                        icontains_op(  # starts with case-sensitive
                            GenericSQLDrugSearchCache.search_cache_codes,
                            search_token,
                        ),
                        3.0,
                    ),
                    (
                        startswith_op(  # starts with case-sensitive
                            GenericSQLDrugSearchCache.search_index_content,
                            search_token,
                        ),
                        1.3 * token_input_position_weight,
                    ),
                    (
                        istartswith_op(  # starts with non-case-sensitive
                            GenericSQLDrugSearchCache.search_index_content,
                            search_token,
                        ),
                        1.2 * token_input_position_weight,
                    ),
                    (
                        contains_op(
                            GenericSQLDrugSearchCache.search_index_content,
                            f" {search_token} ",
                        ),
                        0.6,
                    ),
                    (
                        icontains_op(
                            GenericSQLDrugSearchCache.search_index_content,
                            f" {search_token} ",
                        ),
                        0.5,
                    ),
                    (
                        contains_op(
                            GenericSQLDrugSearchCache.search_index_content,
                            f" {search_token}",
                        ),
                        0.4,
                    ),
                    (
                        icontains_op(
                            GenericSQLDrugSearchCache.search_index_content,
                            f" {search_token}",
                        ),
                        0.3,
                    ),
                    (
                        contains_op(
                            GenericSQLDrugSearchCache.search_index_content,
                            f"{search_token} ",
                        ),
                        0.4,
                    ),
                    (
                        icontains_op(
                            GenericSQLDrugSearchCache.search_index_content,
                            f"{search_token} ",
                        ),
                        0.3,
                    ),
                    (
                        contains_op(
                            GenericSQLDrugSearchCache.search_index_content, search_token
                        ),
                        0.2,
                    ),
                    (
                        icontains_op(
                            GenericSQLDrugSearchCache.search_index_content, search_token
                        ),
                        0.1,
                    ),
                    else_=0,
                )
            )
            # we try to score the match position in the search content. Early macthes will get a bonus
            if get_db_type(config.SQL_DATABASE_URL) != "postgres":
                match_position_statement = func.instr(
                    func.lower(GenericSQLDrugSearchCache.search_index_content),
                    search_token.lower(),
                )
            else:
                match_position_statement = func.strpos(
                    func.lower(GenericSQLDrugSearchCache.search_index_content),
                    search_token.lower(),
                )
            # Adjust to control how quickly score drops off
            match_position_scale_factor: float = 20.0
            max_bonus = 1.0
            score_cases = score_cases.op("+")(
                case(
                    (
                        match_position_statement > 0,
                        literal(max_bonus)
                        / (
                            literal(1.0)
                            + (
                                func.cast(match_position_statement, Float)
                                / literal(match_position_scale_factor)
                            )
                        ),
                    ),
                    else_=0.0,
                )
            )

        query = select(
            GenericSQLDrugSearchCache.id,
            score_cases.label("score"),
        )
        if filter_ref_vals:
            query = query.join(
                DrugData, onclause=GenericSQLDrugSearchCache.id == DrugData.id
            ).join(DrugValRef)

            for filter_ref_field_name, filter_ref_value in filter_ref_vals.items():
                query = query.where(
                    and_(
                        DrugValRef.field_name == str(filter_ref_field_name),
                        DrugValRef.value == str(filter_ref_value),
                    )
                )
        # A drug is obtainable when it has not left the market by date AND its
        # importer's market status does not say otherwise (issue #360). A NULL
        # status means the importer cannot tell, which counts as obtainable.
        if market_accessable is not None:
            today = datetime.date.today()
            not_exited = or_(
                is_(GenericSQLDrugSearchCache.market_exit_date, None),
                GenericSQLDrugSearchCache.market_exit_date > today,
            )
            status_allows = or_(
                is_(GenericSQLDrugSearchCache.market_accessable, None),
                GenericSQLDrugSearchCache.market_accessable == True,
            )
            if market_accessable:
                query = query.where(and_(not_exited, status_allows))
            else:
                # the exact complement, so "yes" and "no" together cover every drug
                query = query.where(
                    or_(
                        and_(
                            is_not(GenericSQLDrugSearchCache.market_exit_date, None),
                            GenericSQLDrugSearchCache.market_exit_date <= today,
                        ),
                        GenericSQLDrugSearchCache.market_accessable == False,
                    )
                )
        query = query.where(score_cases > 0)
        if pagination:
            query = pagination.append_to_query(
                query, ignore_limit=True, ignore_order_by=True
            )
        query = query.order_by(GenericSQLDrugSearchCache.is_custom_drug)
        query = query.order_by(desc("score"))
        query = query.order_by(GenericSQLDrugSearchCache.search_index_content)

        # log.debug(f"DRUG SEARCH QUERY: {query}")
        async with get_async_session_context() as session:
            search_res = await session.exec(query)
            drug_ids_with_score = search_res.all()

            result_count = len(drug_ids_with_score)
            if pagination.limit:
                drug_ids_with_score = drug_ids_with_score[: pagination.limit]
            async with DrugCRUD.crud_context(session=session) as drug_crud:
                drug_crud: DrugCRUD = drug_crud  # typing hint help

                drugs = await drug_crud.get_multiple(
                    ids=[item[0] for item in drug_ids_with_score],
                    keep_result_in_ids_order=True,
                )
                # i do not understand why i need to translate/cast Drug to DrugApiRead object by hand (via drug_to_drugAPI_obj) here because in the "list" endpoint pydantic does it for me... Todo: investigate
                score_map = {item[0]: item[1] for item in drug_ids_with_score}
                search_result_objs = [
                    MedLogSearchEngineResult(
                        drug_id=drug.id,
                        drug=await drug_to_drugAPI_obj(drug),
                        relevance_score=score_map[drug.id],
                    )
                    for drug in drugs
                ]
                return PaginatedResponse(
                    total_count=result_count,
                    count=len(drug_ids_with_score),
                    offset=pagination.offset,
                    items=search_result_objs,
                )

    async def _get_state(self) -> GenericSQLDrugSearchState:
        state = None
        async with get_async_session_context() as session:
            query = select(GenericSQLDrugSearchState)
            res = await session.exec(query)
            state = res.one_or_none()
        if state is None:
            log.debug("Create new GenericSQLDrugSearchState")
            new_state = GenericSQLDrugSearchState()
            await self._save_state(new_state)
            return new_state
        return state

    async def _save_state(
        self, state: GenericSQLDrugSearchState
    ) -> GenericSQLDrugSearchState:
        async with get_async_session_context() as session:
            session.add(state)
            await session.commit()
            await session.refresh(state)
        return state
