from typing import AsyncGenerator, List, Optional, Type
import uuid
from fastapi import Depends
from pathlib import Path, PurePath
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import sessionmaker
import gc
from medlogserver.db._engine import db_engine
from medlogserver.db._session import get_async_session_context
from medlogserver.model.study import Study
from medlogserver.model.study_permission import StudyPermisson
from medlogserver.model.event import Event
from medlogserver.db.user import (
    User,
    UserCRUD,
)
from medlogserver.model.__tables__ import all_tables
from medlogserver.db.user_auth import (
    UserAuth,
    UserAuthCreate,
    UserAuthCRUD,
    AllowedAuthSchemeType,
)

from medlogserver.model.interview import Interview
from medlogserver.model.intake import Intake


from medlogserver.model.drug_data import (
    DrugCodeSystem,
    DrugCode,
    DrugDataSetVersion,
    DrugVal,
    DrugAttrFieldLovItem,
    DrugAttrFieldDefinition,
    DrugData,
)
# also registers the search index tables for create_all() below
from medlogserver.db.drug_data.drug_search import SEARCH_ENGINES  # noqa: F401
from medlogserver.db.worker_job import WorkerJob, WorkerJobCRUD, WorkerJobCreate
from medlogserver.db.drug_data.drug_dataset_version import DrugDataSetVersionCRUD
from medlogserver.log import get_logger
from medlogserver.config import Config
from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_connection
from medlogserver.utils import db_url_for_logging, prepare_sqlite_parent_path_if_needed

log = get_logger()
config = Config()


# db_engine = create_async_engine(str(config.SQL_DATABASE_URL), echo=False, future=True)

from medlogserver.db._session import get_async_session
from sqlalchemy import event, Engine
from sqlite3 import Connection as SQLite3Connection


@event.listens_for(db_engine.sync_engine, "connect")
def incease_sqlite_busy_timeout(dbapi_connection, connection_record):
    if isinstance(
        dbapi_connection,
        (
            SQLite3Connection,
            AsyncAdapt_aiosqlite_connection,
        ),
    ):
        log.debug("SQLite Database: PRAGMA busy_timeout = 5000")
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout = 5000")
        cursor.close()


@event.listens_for(db_engine.sync_engine, "connect")
def enable_foreign_keys_on_sqlite(dbapi_connection, connection_record):
    """SQLlite databases disable foreign key contraints by default. This behaviour would prevents us from using things like cascade deletes.
    This addin enables that on every connect.

    Args:
        dbapi_connection (_type_): _description_
        connection_record (_type_): _description_
    """
    return
    # this is disabled for now, as sqlite does not support nullable composite keys (SIMPLE foreign key mode as defined in SQL-92 Standard)
    # we use nullable composite keys in the drug "Stamm"-model :(
    # instead we force optionally "PRAGMA foreign_keys=ON" on a per delete call base. see MedLog/backend/medlogserver/db/_base_crud.py - CRUDBase.delete()

    # Update Tim: I think this should be obsolete now as we introduced the drug data model V2. We may not have nullable composite keys now in the database. ToDo: Check that and remove this as code
    if isinstance(
        dbapi_connection,
        (
            SQLite3Connection,
            AsyncAdapt_aiosqlite_connection,
        ),
    ):
        log.debug("SQLite Database: Enable PRAGMA foreign_keys")
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


async def create_admin_if_not_exists():
    # https://stackoverflow.com/questions/75150942/how-to-get-a-session-from-async-session-generator-fastapi-sqlalchemy
    # session = await anext(get_async_session())
    async with get_async_session_context() as session:
        async with UserCRUD.crud_context(session) as user_crud:
            user_crud: UserCRUD = user_crud
            admin_user = await user_crud.get_by_user_name(
                user_name=config.ADMIN_USER_NAME, show_deactivated=True
            )
        async with UserAuthCRUD.crud_context(session) as user_auth_crud:
            if admin_user is None:
                log.info(f"Creating admin user {config.ADMIN_USER_NAME}")
                admin_user = User(
                    user_name=config.ADMIN_USER_NAME,
                    email=config.ADMIN_USER_EMAIL,
                    deactivated=False,
                    roles=[config.ADMIN_ROLE_NAME],
                )
                admin_user = await user_crud.create(admin_user)
                admin_user_auth = UserAuthCreate(
                    user_id=admin_user.id,
                    basic_password=config.ADMIN_USER_PW.get_secret_value(),
                    auth_source_type=AllowedAuthSchemeType.basic,
                )
                log.info(f"admin_user_auth {admin_user_auth}")
                await user_auth_crud.create(admin_user_auth)


async def release_grants_of_removed_oidc_providers():
    from medlogserver.access.oidc_sync import release_grants_of_removed_providers
    from medlogserver.db.access_grant import AccessGrantCRUD
    from medlogserver.db.study import StudyCRUD

    async with get_async_session_context() as session:
        await release_grants_of_removed_providers(
            AccessGrantCRUD(session),
            StudyCRUD(session),
            [
                config.get_oidc_provider_mapping(provider)
                for provider in config.AUTH_OIDC_PROVIDERS or []
            ],
        )


async def ensure_drug_importer_not_switched():
    # Switching the drug importer on a database that already holds data of another
    # importer is not supported. The definition tables (and the code system ids, which
    # are not unique per importer) would collide, and stored intakes reference drugs of
    # the old importer. Stop here with a clear message instead of failing somewhere later.
    # Every importer writes its definitions with `importer_name=config.DRUG_IMPORTER_PLUGIN`.
    async with get_async_session_context() as session:
        stored_importer_names = set(
            (await session.exec(select(DrugCodeSystem.importer_name).distinct())).all()
        ) | set(
            (
                await session.exec(
                    select(DrugAttrFieldDefinition.importer_name).distinct()
                )
            ).all()
        )
    foreign_importer_names = stored_importer_names - {config.DRUG_IMPORTER_PLUGIN}
    if not foreign_importer_names:
        return
    previous = ", ".join(f"'{n}'" for n in sorted(foreign_importer_names, key=str))
    log.error(
        f"Switching the drug module is not supported. The database holds drug data of "
        f"DRUG_IMPORTER_PLUGIN={previous}, but MedLog is configured with "
        f"DRUG_IMPORTER_PLUGIN='{config.DRUG_IMPORTER_PLUGIN}'. "
        f"Set DRUG_IMPORTER_PLUGIN back to {previous}, or wipe the database to start over "
        f"with '{config.DRUG_IMPORTER_PLUGIN}' (this deletes all MedLog data, including "
        f"studies and interviews)."
    )
    raise SystemExit(1)


async def sync_drug_field_definitions():
    # The drug field and code definitions are defined in code. Sync them on every boot,
    # otherwise changes only reach the database with the next drug dataset import.
    # see https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues/218
    from medlogserver.db.drug_data.importers import DRUG_IMPORTERS

    log.info("Sync drug field definitions into the database...")
    drug_importer = DRUG_IMPORTERS[config.DRUG_IMPORTER_PLUGIN]()
    try:
        await drug_importer.ensure_field_definitions_in_database()
    except Exception:
        # Outdated definitions only affect UI hints until the next sync, that is no
        # reason to keep the server down.
        log.exception(
            "Could not sync drug field definitions into the database. "
            "The database keeps the previous definitions."
        )


async def create_inital_drug_data_loader_job():
    from medlogserver.worker.tasks import Tasks
    from medlogserver.worker.tasks.drug_data_load import TaskDrugDataLoading
    from medlogserver.model.worker_job import WorkerJobState
    from medlogserver.db.drug_data.drug_update_handler.drug_updater_handler import (
        DrugUpdateHandler,
    )

    if config.DRUG_TABLE_PROVISIONING_SOURCE_DIR is None or (
        config.DRUG_IMPORTER_PLUGIN != "DummyDrugImporterV1"
        and "provisioning_data/dummy_drugset"
        in str(config.DRUG_TABLE_PROVISIONING_SOURCE_DIR)
    ):
        async with get_async_session_context() as session:
            async with (
                WorkerJobCRUD.crud_context(session) as worker_job_crud,
                DrugDataSetVersionCRUD.crud_context(
                    session
                ) as drug_dataset_version_crud,
            ):
                # Check the database first: with drug data in place the web server
                # does not contact the update source at all.
                if await drug_dataset_version_crud.get_current_active() is not None:
                    log.debug(
                        "Drug data is in place. No initial drug data download needed."
                    )
                    return
                log.debug("Create inital Drug Update Job")
                try:
                    await DrugUpdateHandler().trigger_drug_update_active(
                        drug_dataset_version_crud=drug_dataset_version_crud,
                        worker_job_crud=worker_job_crud,
                        extra_job_tags=["init-job", "drug-loading"],
                    )
                except Exception:
                    # An unreachable update source is no reason to keep the server
                    # down. The automatic update of the worker, or a manual update by
                    # an administrator, checks again.
                    log.exception(
                        "Could not check the drug data update source for an initial "
                        "drug dataset. MedLog starts without drug data."
                    )

    else:
        # Import the dataset in DRUG_TABLE_PROVISIONING_SOURCE_DIR. The loader only
        # does that while there is no dataset version yet. Once there is one, a load
        # job would import nothing: the worker start already repairs interrupted
        # imports and rebuilds an outdated search index.
        async with get_async_session_context() as session:
            async with (
                WorkerJobCRUD.crud_context(session) as worker_job_crud,
                DrugDataSetVersionCRUD.crud_context(
                    session
                ) as drug_dataset_version_crud,
            ):
                worker_job_crud: WorkerJobCRUD = worker_job_crud
                if await drug_dataset_version_crud.count() > 0:
                    log.debug(
                        "Drug dataset versions exist. No initial drug data load job needed."
                    )
                    return
                queued_load_jobs = [
                    job
                    for job in await worker_job_crud.list(
                        filter_task=Tasks.DRUG_DATA_LOAD,
                        filter_job_state=WorkerJobState.QUEUED,
                    )
                    if not (job.task_params or {}).get("index_only")
                ]
                if queued_load_jobs:
                    log.debug(
                        "A drug data load job is already queued. No second initial job."
                    )
                    return
                job_id = uuid.uuid4()
                system_job = WorkerJobCreate(
                    id=job_id,
                    user_id=None,
                    task_name=Tasks(Tasks.DRUG_DATA_LOAD).name,
                    task_params={
                        "source_dir": config.DRUG_TABLE_PROVISIONING_SOURCE_DIR,
                    },
                    tags=["init-job", "drug-loading"],
                )
                log.debug(f"Create inital TaskDrugDataLoading Job {system_job}")
                system_job = await worker_job_crud.create(system_job)


async def queue_export_schema_build_if_missing():
    from medlogserver.worker.tasks.export_schema_build import (
        queue_export_schema_build_if_missing,
    )

    await queue_export_schema_build_if_missing()


async def provision_base_data():
    from medlogserver.worker.tasks.provisioning_data_loader import (
        TaskLoadProvisioningData,
    )

    await TaskLoadProvisioningData().work()


async def init_db():
    log.info(
        f"Init DB {db_url_for_logging(config.SQL_DATABASE_URL) or '(URL could not be parsed, not shown)'}"
    )
    sqlite_path = prepare_sqlite_parent_path_if_needed(config.SQL_DATABASE_URL)
    if sqlite_path:
        log.info(f"Using sqlite file at '{sqlite_path}'")
    async with db_engine.connect() as conn:
        # await conn.run_sync(SQLModel.metadata.drop_all)

        log.info(("Create Tables if needed", list(SQLModel.metadata.tables.keys())))
        res = await conn.run_sync(SQLModel.metadata.create_all)
        await conn.commit()

        await create_admin_if_not_exists()
        await release_grants_of_removed_oidc_providers()
        await ensure_drug_importer_not_switched()
        await sync_drug_field_definitions()
        await create_inital_drug_data_loader_job()
        await provision_base_data()
        await queue_export_schema_build_if_missing()
