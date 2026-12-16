"""Prepare database and base data before the web server serves.

The steps sit above the layers they combine: `db/` creates the tables and checks the drug
data, `access/` gives the config administrator its grant and releases the grants of
removed OIDC providers, the worker tasks load the provisioning files and queue jobs.
Keeping the order here, and not in `db/`, lets `db/` stay below `access/` and `worker/`.
"""

from medlogserver.access.bootstrap_admin import ensure_bootstrap_admin
from medlogserver.access.oidc_sync import release_grants_of_removed_providers
from medlogserver.config import Config
from medlogserver.db._init_db import (
    create_inital_drug_data_loader_job,
    ensure_drug_importer_not_switched,
    init_db,
    sync_drug_field_definitions,
)
from medlogserver.db._session import get_async_session_context
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.worker.tasks.export_schema_build import (
    queue_export_schema_build_if_missing,
)
from medlogserver.worker.tasks.provisioning_data_loader import TaskLoadProvisioningData

config = Config()


async def ensure_bootstrap_admin_account():
    async with get_async_session_context() as session:
        await ensure_bootstrap_admin(config, UserCRUD(session), AccessGrantCRUD(session))


async def release_grants_of_removed_oidc_providers():
    async with get_async_session_context() as session:
        await release_grants_of_removed_providers(
            AccessGrantCRUD(session),
            StudyCRUD(session),
            [
                config.get_oidc_provider_mapping(provider)
                for provider in config.AUTH_OIDC_PROVIDERS or []
            ],
        )


async def prepare_server_start():
    """Run every startup step: tables first, then accounts and grants, then drug data,
    provisioning files and the jobs that depend on them."""
    await init_db()
    await ensure_bootstrap_admin_account()
    await release_grants_of_removed_oidc_providers()
    await ensure_drug_importer_not_switched()
    await sync_drug_field_definitions()
    await create_inital_drug_data_loader_job()
    await TaskLoadProvisioningData().work()
    await queue_export_schema_build_if_missing()
