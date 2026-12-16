"""Load the default data and the provisioning files (`APP_PROVISIONING_DATA_YAML_FILES`).

Every entry is created at start if it is missing and left alone otherwise. An entry that can
not be loaded stops the start with a message that names the file and the entry.
"""

from pathlib import Path, PurePath
from typing import Any, Dict, List, Tuple, Type
import importlib

import pydantic
import yaml

from medlogserver.access.provisioning import (
    ProvisioningFileError,
    provision_grant,
    provision_password_login,
    provision_study,
    provision_user,
)
from medlogserver.config import Config
from medlogserver.db._base_crud import CRUDBase
from medlogserver.db._session import get_async_session_context
from medlogserver.db.access_grant import AccessGrantCRUD
from medlogserver.db.event import EventCRUD
from medlogserver.db.intake import IntakeCRUD
from medlogserver.db.interview import InterviewCRUD
from medlogserver.db.study import StudyCRUD
from medlogserver.db.user import UserCRUD
from medlogserver.db.user_auth import UserAuthCRUD
from medlogserver.db.worker_job import WorkerJobCRUD
from medlogserver.log import get_logger
from medlogserver.model.access_grant import AccessGrantProvisioning
from medlogserver.model.study import StudyCreate
from medlogserver.model.user import UserCreate
from medlogserver.model.user_auth import AllowedAuthSchemeType, UserAuthCreate
from medlogserver.utils import to_path
from medlogserver.worker.task import TaskBase


log = get_logger(modulename="Task:Provisioning")
config = Config()
CRUD_classes: List[CRUDBase] = [
    UserCRUD,
    UserAuthCRUD,
    StudyCRUD,
    EventCRUD,
    InterviewCRUD,
    IntakeCRUD,
    WorkerJobCRUD,
]

GRANT_CLASS_PATH = "medlogserver.model.access_grant.AccessGrantProvisioning"
_GRANT_HINT = (
    f"Rights are given as grants: a list under '{GRANT_CLASS_PATH}' with user_id, role, scope "
    "and, for the scope 'study', study_id. Roles: viewer, interviewer, exporter, study_admin "
    "(scope 'study' or 'all_studies'), admin, user_manager, study_coordinator (scope "
    "'instance')."
)
# Forms of rights older files may contain. They never had an effect through provisioning (the
# configured files were not loaded before), so they are refused instead of translated.
_OLD_RIGHTS_CLASS_PATHS = {"medlogserver.model.study_permission.StudyPermisson"}
_OLD_RIGHTS_FIELDS = {"roles"}


class DataProvisioner:
    def __init__(self, data_file: str | Path):
        data_file: Path = to_path(data_file)
        if not data_file.is_file():
            raise ValueError(
                f"Can not provision data from '{data_file}'. Error: Not a file path."
            )
        self.data_file = data_file

    async def run(self):
        try:
            await self._load_file()
        except ProvisioningFileError as error:
            raise ProvisioningFileError(
                f"Provisioning file '{self.data_file.absolute()}': {error}"
            ) from error

    async def _load_file(self):
        with open(self.data_file) as file_object:
            file_content: Dict = yaml.safe_load(file_object) or {}
        if "items" not in file_content:
            raise ProvisioningFileError("Expected a top level key 'items'.")
        for data_item in file_content["items"] or []:
            for class_path, entries in data_item.items():
                await self._load_entries(class_path, entries or [])

    async def _load_entries(self, class_path: str, entries: List[Dict[str, Any]]):
        if class_path in _OLD_RIGHTS_CLASS_PATHS:
            raise ProvisioningFileError(f"'{class_path}' is no longer supported. {_GRANT_HINT}")
        if class_path == GRANT_CLASS_PATH:
            for entry in entries:
                await self._provision_grant(self._validate(AccessGrantProvisioning, entry))
            return
        crud_class, model_class = self._crud_class_and_model_class(class_path)
        log.debug(
            f"Try inserting DB provisioning data for '{class_path}'. Row count: {len(entries)}"
        )
        for entry in entries:
            item = self._validate(model_class, entry)
            async with get_async_session_context() as session:
                await self._create_unless_exists(crud_class, item, session)

    async def _create_unless_exists(self, crud_class: Type[CRUDBase], item, session):
        # Accounts, password logins and studies get the audit event the same change through
        # the API writes. Study data and worker jobs have no audit event anywhere, so the
        # other entries are only inserted.
        if isinstance(item, UserCreate):
            await provision_user(item, UserCRUD(session))
        elif isinstance(item, StudyCreate):
            await provision_study(item, StudyCRUD(session))
        elif (
            isinstance(item, UserAuthCreate)
            and item.auth_source_type == AllowedAuthSchemeType.basic
        ):
            await provision_password_login(item, UserAuthCRUD(session), UserCRUD(session))
        else:
            await crud_class(session).create(item, exists_ok=True)

    def _validate(self, model_class: Type[pydantic.BaseModel], entry: Dict[str, Any]):
        if not isinstance(entry, dict):
            raise ProvisioningFileError(f"Expected a mapping, got: {entry!r}")
        old_fields = _OLD_RIGHTS_FIELDS & set(entry)
        if old_fields:
            raise ProvisioningFileError(
                f"The field(s) {', '.join(sorted(old_fields))} in {entry!r} are no longer "
                f"supported. {_GRANT_HINT}"
            )
        try:
            return model_class.model_validate(entry)
        except pydantic.ValidationError as error:
            raise ProvisioningFileError(
                f"Can not load {entry!r} as {model_class.__name__}: {error}"
            ) from error

    async def _provision_grant(self, entry: AccessGrantProvisioning):
        async with get_async_session_context() as session:
            try:
                await provision_grant(
                    entry, AccessGrantCRUD(session), UserCRUD(session), StudyCRUD(session)
                )
            except ProvisioningFileError as error:
                raise ProvisioningFileError(f"Grant {entry.model_dump(mode='json')}: {error}")

    def _crud_class_and_model_class(self, class_path: str) -> Tuple[Type[CRUDBase], Type]:
        module_path, class_name = class_path.rsplit(".", 1)
        try:
            class_object = getattr(importlib.import_module(module_path), class_name)
        except (ImportError, AttributeError):
            class_object = None
        for crud_class in CRUD_classes:
            if class_object is not None and class_object == crud_class.get_create_cls():
                return crud_class, class_object
        supported = sorted(
            [
                f"{crud_class.get_create_cls().__module__}.{crud_class.get_create_cls().__name__}"
                for crud_class in CRUD_classes
            ]
            + [GRANT_CLASS_PATH]
        )
        raise ProvisioningFileError(
            f"'{class_path}' can not be provisioned. Supported: {', '.join(supported)}."
        )


class TaskLoadProvisioningData(TaskBase):
    async def work(self):
        log.info("Loading default data...")
        import __main__

        root_path = Path(__main__.__file__).parent
        default_data_yaml_path = Path(
            PurePath(root_path, Path(config.APP_PROVISIONING_DEFAULT_DATA_YAML_FILE))
        )
        await DataProvisioner(default_data_yaml_path).run()
        for data_source_file in config.APP_PROVISIONING_DATA_YAML_FILES:
            log.info(f"Load provisioning data from {data_source_file}")
            await DataProvisioner(data_source_file).run()
        return None
