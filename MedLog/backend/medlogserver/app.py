import inspect
import json

from typing import Dict, List, Callable
from contextlib import asynccontextmanager

from dataclasses import dataclass
from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware
from fastapi.middleware.cors import CORSMiddleware
from medlogserver.api.proxy_headers import ExternalUrlMiddleware
from medlogserver.api.routers_map import mount_fast_api_routers
from medlogserver.api.access_refusal_docs import install_openapi_with_access_refusals
from medlogserver.access.errors import AccessDenied, access_denied_handler
from medlogserver.access.roles import check_role_registry
from medlogserver.access.guards import check_every_capability_has_a_route
from pathlib import Path

from fastapi.openapi.utils import get_openapi

import medlogserver
from medlogserver.utils import get_version
from medlogserver.config import Config
from medlogserver.log import get_logger


log = get_logger()
config = Config()


@dataclass
class AppLifespanCallback:
    func: Callable
    params: Dict | None = None

    def is_async(self):
        return inspect.iscoroutinefunction(self.func)


class FastApiAppContainer:
    def __init__(self):
        self.shutdown_callbacks: List[AppLifespanCallback] = []
        self.startup_callbacks: List[AppLifespanCallback] = []
        self.app = FastAPI(
            title="MedLog REST API",
            version=get_version(),
            # openapi_url=f"{settings.api_v1_prefix}/openapi.json",
            # debug=settings.debug,
            lifespan=self._app_lifespan,
        )
        # Refuse to start with an inconsistent role registry.
        check_role_registry()
        self.app.add_exception_handler(AccessDenied, access_denied_handler)
        self._mount_routers()
        check_every_capability_has_a_route(self.app)
        install_openapi_with_access_refusals(self.app)
        self._apply_api_middleware()

    def add_startup_callback(self, func: Callable, params: Dict | None = None):
        self.startup_callbacks.append(AppLifespanCallback(func=func, params=params))

    def add_shutdown_callback(self, func: Callable, params: Dict | None = None):
        self.shutdown_callbacks.append(AppLifespanCallback(func=func, params=params))

    def dump_open_api_specification(self, json_file_path: Path):
        if json_file_path.suffix.upper() not in [".JSON"]:
            json_file_path = Path(json_file_path, "openapi.json")
        json_parent_dir_path = json_file_path.parent
        json_parent_dir_path.mkdir(exist_ok=True, parents=True)
        # f"{Path(__file__).parent}/../../openapi.json"
        """
        openapi_spec = (
            get_openapi(
                title=self.app.title,
                version=self.app.version,
                openapi_version=self.app.openapi_version,
                description=self.app.description,
                routes=self.app.routes,
            ),
        )
        """
        openapi_spec = self.app.openapi()
        with open(json_file_path, "w") as f:
            json.dump(
                openapi_spec,
                f,
                sort_keys=False,
                indent=2,
            )

    @asynccontextmanager
    async def _app_lifespan(self, app: FastAPI):
        # https://fastapi.tiangolo.com/advanced/events/#lifespan
        for cb in self.startup_callbacks:
            params = cb.params if cb.params else {}
            if cb.is_async():
                await cb.func(**params)
            else:
                cb.func(**params)

        yield
        for cb in self.shutdown_callbacks:
            params = cb.params if cb.params else {}
            if cb.is_async():
                await cb.func(**params)
            else:
                cb.func(**params)

    def _apply_api_middleware(self):
        allow_origins = []
        for oidc_config in config.AUTH_OIDC_PROVIDERS:
            if oidc_config.ENABLED:
                allow_origins.append(
                    str(oidc_config.CONFIGURATION_ENDPOINT)
                    .replace("//", "##")
                    .split("/", 1)[0]
                    .replace("##", "//")
                )

        allow_origins.extend(
            [
                str(config.CLIENT_URL).rstrip("/"),
                str(config.get_server_url()).rstrip("/"),
            ]
        )
        allow_origins = set(allow_origins)
        log.info(f"Origin allowed: {allow_origins}")
        self.app.add_middleware(
            CORSMiddleware,
            allow_origins=set(allow_origins),
            allow_methods=["*"],
            allow_headers=["*"],
            allow_credentials=True,
        )
        self.app.add_middleware(
            SessionMiddleware,
            secret_key=config.SERVER_SESSION_SECRET.get_secret_value(),
        )
        # Added last, so it ends up outermost: every middleware and route below
        # sees a scope that already describes the externally visible request.
        log.info(
            f"Public URL: {config.get_server_url()}, "
            f"trusted proxies: {config.SERVER_TRUSTED_PROXIES}"
        )
        for warning in config.get_config_deprecation_warnings():
            log.warning(warning)
        self.app.add_middleware(
            ExternalUrlMiddleware,
            trusted_proxies=config.SERVER_TRUSTED_PROXIES,
            forced_scheme=config.get_public_scheme(),
            forced_host=config.get_public_hostname(),
        )

    def _mount_routers(self):
        mount_fast_api_routers(self.app)


fast_api_app_container = FastApiAppContainer()
