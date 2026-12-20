from __future__ import annotations

import html
import os
import re
import shutil
import threading
from typing import Any, override
from urllib.parse import quote

import quart
import structlog
from asgiref.typing import (
    Scope,
)
from jsonschema import Draft7Validator

from kaithem.api import api_keys
from kaithem.api import modules as modules_api
from kaithem.api.proxies import PathProxy
from kaithem.api.resource_types import (
    BasicResourceType,
    ResourceTypeRuntimeObject,
    resource_type_from_schema,
)
from kaithem.src import modules_state

from .appconfig import ConfigError, ContainerAppConfig, load_config
from .constants import (
    APP_PRIORITY,
    APP_RESOURCE_TYPE,
    DEFAULT_PERMISSIONS,
    DEV_PATH_SUFFIX,
    INSTANCE_PRIORITY,
    INSTANCE_RESOURCE_TYPE,
    PAGE_URL,
)
from .provisioning import (
    DEFAULT_TEMPLATE,  # noqa: F401 - re-exported for callers and tests
    TEMPLATES,  # noqa: F401 - re-exported for callers and tests
    copy_instance_seed,
    provision_builtin,
    provision_clone,
    provision_custom,
)
from .runtime import ContainerRuntime, sandbox_dir
from .static_apps import StaticFilesApp

logger = structlog.get_logger(__name__)

#: Legal characters in a URL slug (also the schema pattern below).
_SLUG_PATTERN = r"^([a-z][a-z0-9-_]*)?$"
_SLUG_RE = re.compile(_SLUG_PATTERN)

APP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "default": ""},
        "permissions": {
            "type": "array",
            "items": {"type": "string"},
            "default": list(DEFAULT_PERMISSIONS),
        },
        "service_user": {"type": "string", "default": "__guest__"},
        "env_config": {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "default": {},
        },
    },
    "additionalProperties": False,
}

APP_DEFAULT: dict[str, Any] = {
    "title": "",
    "permissions": list(DEFAULT_PERMISSIONS),
    "service_user": "__guest__",
    "env_config": {},
}

INSTANCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "app": {"type": "string", "default": ""},
        "name": {"type": "string", "default": "", "pattern": _SLUG_PATTERN},
        "title": {"type": "string", "default": ""},
        "boot": {"type": "boolean", "default": True},
        "env_config": {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "default": {},
        },
    },
    "required": ["app"],
    "additionalProperties": False,
}

INSTANCE_DEFAULT: dict[str, Any] = {
    "app": "",
    "name": "",
    "title": "",
    "boot": True,
    "env_config": {},
}


def _require_slug(value: str, what: str) -> str:
    value = value.strip()
    if not value or not _SLUG_RE.match(value):
        raise ValueError(
            f"{what} {value!r} must be a URL slug of lowercase letters, "
            "digits and dashes"
        )
    return value


def resolve_name(configured: str | None, resource: str) -> str:
    """Return the URL slug for an instance, defaulting to its resource."""
    slug = (configured or "").strip() or resource
    return _require_slug(slug, "Instance name")


def _app_kind(config: ContainerAppConfig | None) -> str | None:
    """Web main's type, else 'daemon' when mains exist, else None."""
    if config is None or not config.mains:
        return None
    for main in config.mains:
        if main.get("type") in ("webserver", "staticfiles"):
            return str(main["type"])
    return "daemon"


def _web_main(config: ContainerAppConfig | None) -> dict[str, Any] | None:
    if config is None:
        return None
    for main in config.mains:
        if main.get("type") in ("webserver", "staticfiles"):
            return dict(main)  # type: ignore[arg-type]
    return None


def _project_paths(module: str, resource: str) -> tuple[str, str]:
    """Return ``(root, app_folder)`` for an app resource.

    Everything lives under ``__filedata__/<resource>.d`` so the module UI
    shows the whole project tree instead of hiding it in a dot folder.
    """
    root = modules_state.filename_for_file_resource(module, resource + ".d")
    return root, os.path.join(root, "app")


def _instance_data_dir(module: str, resource: str) -> str:
    """Return the persistent data folder for an instance resource."""
    root = modules_state.filename_for_file_resource(module, resource + ".d")
    return os.path.join(root, "data")


def _save_env_config(
    module: str, resource: str, values: dict[str, str]
) -> None:
    """Persist env config values in the resource data.

    ``raw_insert_resource`` swaps the stored resource without calling
    ``on_update``, so a running app and its containers are left alone;
    only the next command launch picks up the new environment.
    """
    with modules_state.modulesLock:
        current = modules_state.ActiveModules[module][resource]
        data = modules_state.mutable_copy_resource(current)
        data.setdefault("data", {})["env_config"] = {
            str(key): str(value) for key, value in values.items()
        }
        modules_state.raw_insert_resource(module, resource, data)


def _register_directory_resources(
    module: str, resource: str, children: list[str]
) -> None:
    """Expose the project folders as directory resources.

    Called from ``on_load`` while the modules lock is held, so it must not
    call :func:`modules_state.importFiledataFolderStructure` (which takes
    the same non-reentrant lock).  Inserting the entries directly is safe
    because the loader snapshots the resource list before iterating.
    """
    module_resources = modules_state.ActiveModules.setdefault(module, {})
    base = resource + ".d"
    module_resources.setdefault(base, {"resource": {"type": "directory"}})
    for child in children:
        module_resources.setdefault(
            f"{base}/{child}", {"resource": {"type": "directory"}}
        )


class ContainerAppResource(ResourceTypeRuntimeObject):
    """Runtime state for one ``container_app`` resource."""

    def __init__(self, module: str, resource: str, data: dict[str, Any]):
        self.module = module
        self.resource = resource
        self.data = data
        self.error: str | None = None
        self.config: ContainerAppConfig | None = None
        self.sandbox_runtime: ContainerRuntime | None = None
        self.api_key: api_keys.EphemeralApiKey | None = None
        self.proxy: PathProxy | StaticFilesApp | None = None
        self._dev = False
        self._closed = False

        self.project_root, self.project_folder = _project_paths(
            module, resource
        )

        os.makedirs(self.project_folder, exist_ok=True)
        _register_directory_resources(module, resource, ["app"])
        self._load_sandbox_runtime()

    # -- Setup ----------------------------------------------------------

    @property
    def title(self) -> str:
        return self.data.get("title") or self.resource

    @property
    def dev_prefix(self) -> str:
        """URL prefix the dev runtime is served from."""
        return "/apps/" + _require_slug(
            self.resource + DEV_PATH_SUFFIX, "Dev path"
        )

    def _load_sandbox_runtime(self) -> None:
        """(Re)read ``container-app.toml`` and rebuild the runtime."""
        self._close_runtime()
        try:
            config = load_config(
                self.project_folder, project_name=self.resource
            )
        except ConfigError as exc:
            self.config = None
            self.error = str(exc)
            return

        owner = f"app:{self.module}:{self.resource}"
        self.config = config
        self.error = None
        self.sandbox_runtime = ContainerRuntime(
            owner_id=owner,
            project_folder=self.project_folder,
            data_dir=sandbox_dir(owner),
            base_path=self.dev_prefix,
            env_base_dir=self.project_root,
            env_values=self.env_values,
            project_name=self.resource,
        )
        self.api_key = api_keys.add_ephemeral_api_key(self.service_user)
        self.sandbox_runtime.api_key = self.api_key.key

    @property
    def service_user(self) -> str:
        return self.data.get("service_user") or "__guest__"

    @property
    def permissions(self) -> list[str]:
        return list(self.data.get("permissions") or [])

    def _close_runtime(self) -> None:
        self._unmount()
        if self.sandbox_runtime is not None:
            try:
                self.sandbox_runtime.close()
            except Exception:
                logger.exception("Failed to close container app runtime")
            self.sandbox_runtime = None
        if self.api_key is not None:
            self.api_key.remove()
            self.api_key = None
        self._dev = False

    def _unmount(self) -> None:
        if self.proxy is not None:
            try:
                self.proxy.close()
            except Exception:
                logger.exception("Failed to close container app proxy")
            self.proxy = None

    def _require_runtime(self) -> ContainerRuntime:
        """Gets a runtime and unsures config is new"""
        rt = self.sandbox_runtime
        if rt is None:
            raise RuntimeError(self.error or "Container app is not set up")
        rt.reload_config()
        return rt

    # -- Introspection --------------------------------------------------

    @property
    def status(self) -> str:
        if self._dev:
            return "dev running"
        if self.sandbox_runtime is None:
            return "dev idle"
        return self.sandbox_runtime.status

    @property
    def is_dev(self) -> bool:
        return self._dev

    @property
    def app_kind(self) -> str | None:
        return _app_kind(self.config)

    def get_commands(self) -> list[dict[str, Any]]:
        if self.sandbox_runtime is None:
            return []
        return self.sandbox_runtime.get_commands()

    def get_fixtures(self) -> list[dict[str, Any]]:
        if self.sandbox_runtime is None:
            return []
        return self.sandbox_runtime.get_fixtures()

    def get_mains(self) -> list[dict[str, Any]]:
        if self.sandbox_runtime is None:
            return []
        return self.sandbox_runtime.get_mains()

    def get_pages(self) -> list[dict[str, Any]]:
        if self.sandbox_runtime is None:
            return []
        return self.sandbox_runtime.get_pages()

    def start_fixture(self, name: str) -> None:
        self._require_runtime().start_fixture(name)

    def stop_fixture(self, name: str, force: bool = False) -> None:
        self._require_runtime().stop_fixture(name, force=force)

    def start_main(self, index: int) -> None:
        self._require_runtime().start_main(index)

    def stop_main(self, index: int, force: bool = False) -> None:
        self._require_runtime().stop_main(index, force=force)

    def stop_action(self, name: str, force: bool = False) -> None:
        self._require_runtime().stop_action(name, force=force)

    def write_input(self, node_id: str, data: str) -> bool:
        if self.sandbox_runtime is None:
            return False
        return self.sandbox_runtime.write_input(node_id, data)

    def is_built(self) -> bool:
        return bool(self.sandbox_runtime and self.sandbox_runtime.is_built())

    def get_log(self) -> str:
        if self.sandbox_runtime is None:
            return ""
        return self.sandbox_runtime.get_command_log("app")

    def get_environment(self) -> dict[str, str]:
        if self.sandbox_runtime is None:
            return {}
        return self.sandbox_runtime.get_environment()

    @property
    def env_values(self) -> dict[str, str]:
        """Stored overrides for the app's ``[[env-config]]`` entries."""
        return dict(self.data.get("env_config") or {})

    def get_env_config(self) -> dict[str, Any]:
        """Describe the app's editable settings for the admin page."""
        return {
            "entries": list(self.config.env_config) if self.config else [],
            "values": self.env_values,
            "inherited": {},
            "base_dir": self.project_root,
            "scope": "app",
        }

    def refresh_env_config(self) -> None:
        """Push the effective values to this app and its instances."""
        if self.sandbox_runtime is not None:
            self.sandbox_runtime.set_env_config(
                self.env_values, self.project_root
            )
        for instance in self.instances():
            instance.refresh_env_config()

    def set_env_values(self, values: dict[str, str]) -> None:
        """Save new overrides and apply them to the next command launch."""
        _save_env_config(self.module, self.resource, values)
        self.data["env_config"] = dict(values)
        self.refresh_env_config()

    def instances(self) -> list[ContainerAppInstanceResource]:
        """Return every loaded instance that runs this app."""
        return _instances_for(self.module, self.resource)

    # -- Control --------------------------------------------------------

    def start_dev(self) -> None:
        """Run the app in dev mode with an ephemeral data folder."""
        runtime = self._require_runtime()
        if self.app_kind is None:
            raise RuntimeError("This project has no main entries")
        self._mount()
        runtime.start(dev=True)
        self._dev = True

    def stop_dev(self) -> None:
        """Stop the dev runtime and unmount its preview path."""
        if self.sandbox_runtime is not None:
            try:
                self.sandbox_runtime.stop()
            except Exception:
                logger.exception("Failed to stop container app dev runtime")
        self._unmount()
        self._dev = False

    def run_script(self, name: str) -> None:
        self._require_runtime().run_script(name)

    def stop_script(self, name: str) -> None:
        self._require_runtime().stop_script(name)

    def stop_app(self) -> None:
        """Stop the app from its console toolbar."""
        self.stop_dev()

    def delete_runtime(self) -> None:
        self._require_runtime().delete_runtime()

    def reload(self) -> None:
        """Re-read the project config and remount."""
        if self._dev:
            self.stop_dev()
        self._load_sandbox_runtime()

    # -- Proxy ----------------------------------------------------------

    def _mount(self) -> None:
        if self.proxy is not None:
            return
        self.config = load_config(
            self.project_folder, project_name=self.resource
        )
        runtime = self._require_runtime()
        web = _web_main(self.config)
        if web is None:
            return
        title = f"{self.title} (dev)"
        if web["type"] == "webserver":
            self.proxy = PathProxy(
                prefix=self.dev_prefix,
                target=f"http://127.0.0.1:{web['port']}",
                title=title,
                permissions=self.permissions,
                module=self.module,
                resource=self.resource,
                request_header_interceptors=[self._inject_api_key],
            )
        else:
            self.proxy = StaticFilesApp(
                prefix=self.dev_prefix,
                source_dir=runtime.static_source_dir(web),
                title=title,
                permissions=self.permissions,
                module=self.module,
                resource=self.resource,
            )

    def _inject_api_key(
        self, scope: Scope, user: str, headers: dict[str, str]
    ) -> dict[str, str] | None:
        if self.api_key is None:
            return None
        new_headers = dict(headers)
        new_headers[api_keys.API_KEY_HEADER] = self.api_key.key
        return new_headers

    # -- Teardown -------------------------------------------------------

    @override
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._close_runtime()


class ContainerAppInstanceResource(ResourceTypeRuntimeObject):
    """Runtime state for one ``container_app_instance`` resource."""

    def __init__(self, module: str, resource: str, data: dict[str, Any]):
        self.module = module
        self.resource = resource
        self.data = data
        self.error: str | None = None
        self.name = ""
        self.config: ContainerAppConfig | None = None
        self.runtime: ContainerRuntime | None = None
        self.api_key: api_keys.EphemeralApiKey | None = None
        self.proxy: PathProxy | StaticFilesApp | None = None
        self.app_module: str | None = None
        self.app_resource: str | None = None
        self._closed = False

        self.project_folder = ""
        self.data_dir = _instance_data_dir(module, resource)

        _register_instance(self)
        try:
            self.name = resolve_name(self.data.get("name"), resource)
            self._setup()
        except Exception as exc:
            logger.exception(
                "Failed to set up container app instance %s/%s",
                module,
                resource,
            )
            self.error = str(exc)

    # -- Setup ----------------------------------------------------------

    def _setup(self) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        _register_directory_resources(self.module, self.resource, ["data"])
        app_module, app_resource, app_data = self._resolve_app()
        self.app_module = app_module
        self.app_resource = app_resource

        app_root, self.project_folder = _project_paths(app_module, app_resource)
        config = load_config(self.project_folder, project_name=self.name)

        owner = f"instance:{self.module}:{self.resource}"
        self.config = config
        self.runtime = ContainerRuntime(
            owner_id=owner,
            project_folder=self.project_folder,
            data_dir=self.data_dir,
            base_path=self.base_path,
            env_base_dir=os.path.dirname(self.data_dir),
            env_values=self.effective_env_values(),
            project_name=self.name,
        )
        self.api_key = api_keys.add_ephemeral_api_key(
            app_data.get("service_user") or "__guest__"
        )
        self.runtime.api_key = self.api_key.key
        self._mount()

        if self.boots and self.runtime.is_built():
            threading.Thread(
                target=self._boot_start,
                daemon=True,
                name=f"capp-boot-{self.module}-{self.resource}",
            ).start()

    def _resolve_app(
        self,
    ) -> tuple[str, str, dict[str, Any]]:
        spec = str(self.data.get("app") or "").strip()
        app_module, _, app_resource = spec.partition(":")
        app_module = app_module.strip()
        app_resource = app_resource.strip()
        if not app_module or not app_resource:
            raise ValueError("'app' must be a 'module:resource' reference")

        resource_type: BasicResourceType = modules_state.resource_types[
            APP_RESOURCE_TYPE
        ]  # ty: ignore[invalid-assignment]
        app = None
        if resource_type is not None:
            app = resource_type.runtime_objects.get((app_module, app_resource))
        if app is None:
            raise ValueError(f"No container app {app_module}:{app_resource}")
        return app_module, app_resource, app.data

    def _mount(self) -> None:
        if self.proxy is not None:
            return
        runtime = self._require_runtime()
        self.config = load_config(self.project_folder, project_name=self.name)

        assert self.config is not None
        web = _web_main(self.config)
        if web is None:
            return
        title = self.data.get("title") or f"{self.app_resource} ({self.name})"
        if web["type"] == "webserver":
            self.proxy = PathProxy(
                prefix=self.base_path,
                rewrite=[("^/$", "/index")],
                target=f"http://127.0.0.1:{web['port']}",
                title=title,
                module=self.module,
                resource=self.resource,
                request_header_interceptors=[self._inject_api_key],
                permissions_provider=self._permissions_provider,
            )
        else:
            self.proxy = StaticFilesApp(
                prefix=self.base_path,
                source_dir=runtime.static_source_dir(web),
                title=title,
                module=self.module,
                resource=self.resource,
                permissions_provider=self._permissions_provider,
            )

    def _inject_api_key(
        self,
        scope: Scope,
        user: str,
        headers: dict[str, str],
    ) -> dict[str, str] | None:
        if scope["type"] == "lifespan":
            return None
        if self.api_key is None:
            return None
        new_headers = dict(headers)
        new_headers[api_keys.API_KEY_HEADER] = self.api_key.key
        return new_headers

    def _permissions_provider(self) -> list[str]:
        """Read the app's current permissions on every request.

        Looking them up live keeps access correct when the app is edited
        while an instance is running, and is robust to load order.
        """
        # pyrefly: ignore [bad-assignment]
        resource_type: BasicResourceType = modules_state.resource_types.get(
            APP_RESOURCE_TYPE
        )
        app = None
        if resource_type is not None:
            assert self.app_module is not None
            assert self.app_resource is not None
            app = resource_type.runtime_objects.get(
                (self.app_module, self.app_resource)
            )
        if app is None:
            return list(DEFAULT_PERMISSIONS)
        return list(app.data.get("permissions") or [])

    def _boot_start(self) -> None:
        try:
            self.start()
        except Exception as exc:
            logger.exception("Failed to start container app instance")
            self.error = str(exc)

    def _require_runtime(self) -> ContainerRuntime:
        if self.runtime is None:
            raise RuntimeError(self.error or "Container app is not set up")
        return self.runtime

    # -- Introspection --------------------------------------------------

    @property
    def base_path(self) -> str:
        return "/apps/" + self.name

    @property
    def boots(self) -> bool:
        return bool(self.data.get("boot", True))

    @property
    def app_kind(self) -> str | None:
        return _app_kind(self.config)

    @property
    def is_static(self) -> bool:
        return self.app_kind == "staticfiles"

    @property
    def status(self) -> str:
        if self.runtime is None:
            return "stopped"
        if self.is_static:
            return "running" if self.runtime.is_built() else "stopped"
        return self.runtime.status

    def is_running(self) -> bool:
        if self.runtime is None:
            return False
        if self.is_static:
            return self.runtime.is_built()
        return self.runtime.status in ("running", "loading", "dev")

    def is_built(self) -> bool:
        return bool(self.runtime and self.runtime.is_built())

    def get_commands(self) -> list[dict[str, Any]]:
        if self.runtime is None:
            return []
        return self.runtime.get_commands()

    def get_fixtures(self) -> list[dict[str, Any]]:
        if self.runtime is None:
            return []
        return self.runtime.get_fixtures()

    def get_mains(self) -> list[dict[str, Any]]:
        if self.runtime is None:
            return []
        return self.runtime.get_mains()

    def get_pages(self) -> list[dict[str, Any]]:
        if self.runtime is None:
            return []
        return self.runtime.get_pages()

    def start_fixture(self, name: str) -> None:
        self._require_runtime().start_fixture(name)

    def stop_fixture(self, name: str, force: bool = False) -> None:
        self._require_runtime().stop_fixture(name, force=force)

    def start_main(self, index: int) -> None:
        self._require_runtime().start_main(index)

    def stop_main(self, index: int, force: bool = False) -> None:
        self._require_runtime().stop_main(index, force=force)

    def stop_action(self, name: str, force: bool = False) -> None:
        self._require_runtime().stop_action(name, force=force)

    def write_input(self, node_id: str, data: str) -> bool:
        if self.runtime is None:
            return False
        return self.runtime.write_input(node_id, data)

    def get_log(self) -> str:
        if self.runtime is None:
            return ""
        return self.runtime.get_command_log("app")

    def get_environment(self) -> dict[str, str]:
        if self.runtime is None:
            return {}
        return self.runtime.get_environment()

    @property
    def env_values(self) -> dict[str, str]:
        """Overrides this instance stores on top of the app's values."""
        return dict(self.data.get("env_config") or {})

    def _app_runtime(self) -> ContainerAppResource | None:
        # pyrefly: ignore [bad-assignment]
        resource_type: BasicResourceType = modules_state.resource_types.get(
            APP_RESOURCE_TYPE
        )  # ty: ignore[invalid-assignment]
        if resource_type is None:
            return None
        if self.app_module is None or self.app_resource is None:
            return None
        return resource_type.runtime_objects.get(
            (self.app_module, self.app_resource)
        )

    def inherited_env_values(self) -> dict[str, str]:
        """The app's stored values this instance inherits."""
        app = self._app_runtime()
        if app is None:
            return {}
        return dict(app.data.get("env_config") or {})

    def effective_env_values(self) -> dict[str, str]:
        """App values with this instance's overrides applied."""
        return {**self.inherited_env_values(), **self.env_values}

    def get_env_config(self) -> dict[str, Any]:
        """Describe the instance's editable settings for the admin page."""
        return {
            "entries": list(self.config.env_config) if self.config else [],
            "values": self.env_values,
            "inherited": self.inherited_env_values(),
            "base_dir": os.path.dirname(self.data_dir),
            "scope": "instance",
        }

    def refresh_env_config(self) -> None:
        """Recompute effective values after the app's config changed."""
        if self.runtime is not None:
            self.runtime.set_env_config(
                self.effective_env_values(),
                os.path.dirname(self.data_dir),
            )

    def set_env_values(self, values: dict[str, str]) -> None:
        """Save new overrides for this instance only."""
        _save_env_config(self.module, self.resource, values)
        self.data["env_config"] = dict(values)
        self.refresh_env_config()

    # -- Control --------------------------------------------------------

    def start(self) -> None:
        if self.runtime is None:
            raise RuntimeError(self.error or "Container app is not set up")
        if self.app_kind is None:
            raise RuntimeError("This project has no main entries")
        self.runtime.start(dev=False)

    def stop(self) -> None:
        if self.runtime is not None:
            self.runtime.stop()

    def stop_app(self) -> None:
        """Stop the app from its console toolbar."""
        if self.runtime is not None:
            self.runtime.stop()

    def run_script(self, name: str) -> None:
        self._require_runtime().run_script(name)

    def stop_script(self, name: str) -> None:
        self._require_runtime().stop_script(name)

    def delete_runtime(self) -> None:
        self._require_runtime().delete_runtime()

    def reload(self) -> None:
        """Re-read the app config and rebuild this instance's runtime."""
        self._teardown_runtime()
        self.error = None
        try:
            self._setup()
        except Exception as exc:
            logger.exception("Failed to reload container app instance")
            self.error = str(exc)

    # -- Teardown -------------------------------------------------------

    @override
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _unregister_instance(self.module, self.resource)
        self._teardown_runtime()

    def _teardown_runtime(self) -> None:
        if self.proxy is not None:
            try:
                self.proxy.close()
            except Exception:
                logger.exception("Failed to close container app proxy")
            self.proxy = None
        if self.runtime is not None:
            try:
                self.runtime.close()
            except Exception:
                logger.exception("Failed to close container app runtime")
            self.runtime = None
        if self.api_key is not None:
            self.api_key.remove()
            self.api_key = None


# -- Instance registry --------------------------------------------------
#
# Instances are tracked here, guarded by a lock, so an app can find the
# instances that run it without iterating the resource type's live dict
# from another thread.

_instances: dict[tuple[str, str], ContainerAppInstanceResource] = {}
_instances_lock = threading.Lock()


def _register_instance(obj: ContainerAppInstanceResource) -> None:
    with _instances_lock:
        _instances[(obj.module, obj.resource)] = obj


def _unregister_instance(module: str, resource: str) -> None:
    with _instances_lock:
        _instances.pop((module, resource), None)


def _instances_for(
    app_module: str, app_resource: str
) -> list[ContainerAppInstanceResource]:
    with _instances_lock:
        return [
            obj
            for obj in _instances.values()
            if obj.app_module == app_module and obj.app_resource == app_resource
        ]


# -- Interactive creation -----------------------------------------------

#: Ways the create page can obtain the project's initial files.
CREATE_MODES: tuple[str, ...] = ("builtin", "custom", "clone")

APP_VALIDATOR = Draft7Validator(APP_SCHEMA)


def _create_dir(path: str) -> str:
    """Return the folder a new app created from ``path`` belongs in.

    Browsing a project in the module UI exposes synthetic
    ``<resource>.d`` directory resources (e.g. ``test.d/app``).  A new
    app cannot live inside that filedata tree -- resource names may
    not contain ``.`` -- so it belongs beside the containing app or
    instance: everything from the first ``.d`` segment on is dropped.
    """
    kept: list[str] = []
    for segment in path.strip().strip("/").split("/"):
        if segment.endswith(".d"):
            break
        if segment:
            kept.append(segment)
    return "/".join(kept)


def _app_create_page(module: str, path: str) -> quart.Response:
    """Redirect the module's "add resource" flow to the Lit create page."""
    query = (
        "mode=create"
        f"&module={quote(module, safe='')}"
        f"&dir={quote(_create_dir(path), safe='')}"
    )
    return quart.redirect(f"{PAGE_URL}?{query}")  # type: ignore[return-value]


def _provision(
    mode: str, body: dict[str, Any], project_folder: str
) -> str | None:
    """Fill the project folder and return the instance seed, if any."""
    repo = str(body.get("repo") or "")
    branch = str(body.get("branch") or "")
    if mode == "builtin":
        template = str(body.get("template") or DEFAULT_TEMPLATE)
        return provision_builtin(template, project_folder)
    if mode == "custom":
        return provision_custom(repo, branch, project_folder)
    if mode == "clone":
        return provision_clone(repo, branch, project_folder)
    raise ValueError(f"Unknown creation mode {mode!r}")


def _create_default_instance(module: str, resource: str, seed: str) -> None:
    """Create the ``<app>_default`` instance seeded from a template.

    The data is copied before the instance resource exists so its boot
    hook sees the template's files rather than an empty directory.
    """
    instance_name = f"{resource.replace('/', '_')}_default"
    if instance_name in modules_state.ActiveModules.get(module, {}):
        return
    copy_instance_seed(seed, _instance_data_dir(module, instance_name))
    data = {
        "app": f"{module}:{resource}",
        "name": instance_name,
        "title": "",
        "boot": True,
    }
    with modules_api.modules_lock:
        try:
            modules_api.insert_resource(
                module,
                instance_name,
                {
                    "name": instance_name,
                    "data": data,
                    "resource": {"type": INSTANCE_RESOURCE_TYPE},
                },
            )
        except ValueError:
            logger.debug("Default instance already exists")


def _remove_resource_quietly(module: str, resource: str) -> None:
    try:
        with modules_api.modules_lock:
            modules_api.delete_resource(module, resource)
    except Exception:
        logger.exception("Failed to roll back container app creation")


def create_container_app(module: str, body: dict[str, Any]) -> str:
    """Create a container app from the interactive create page.

    The project files are laid down first by the selected mode, then the
    resource is registered, then the default instance is created only when
    the template shipped an ``instance-template`` seed.  Returns the new
    resource's key in the module.
    """
    name = _require_slug(str(body.get("name") or ""), "Resource name")
    dir_path = _create_dir(str(body.get("dir") or ""))
    resource = f"{dir_path}/{name}" if dir_path else name
    try:
        modules_state.check_forbidden(resource)
    except ValueError as exc:
        raise ValueError(
            f"Cannot create container app in folder {dir_path!r}: {exc}"
        ) from exc

    mode = str(body.get("mode") or "builtin")
    if mode not in CREATE_MODES:
        raise ValueError(f"Unknown creation mode {mode!r}")

    if module not in modules_state.ActiveModules:
        raise ValueError(f"No module {module!r}")
    if modules_state.is_module_readonly(module):
        raise PermissionError("Module is read only")
    if resource in modules_state.ActiveModules[module]:
        raise ValueError(f"Resource {resource!r} already exists")

    data = dict(body.get("settings") or {})
    try:
        APP_VALIDATOR.validate(data)
    except Exception as exc:
        raise ValueError(f"Invalid app data: {exc}") from exc
    resource_data = {
        "name": name,
        "data": data,
        "resource": {"type": APP_RESOURCE_TYPE},
    }

    root, project_folder = _project_paths(module, resource)
    created = False
    try:
        seed = _provision(mode, body, project_folder)
        with modules_api.modules_lock:
            modules_api.insert_resource(module, resource, resource_data)
        created = True
        if seed is not None:
            _create_default_instance(module, resource, seed)
    except Exception:
        # Leave no half-made project behind so the name can be reused.
        if created:
            _remove_resource_quietly(module, resource)
        shutil.rmtree(root, ignore_errors=True)
        raise

    return resource


def _app_blurb(obj: ContainerAppResource, module: str, resource: str) -> str:
    """Render the module page summary for a container app."""
    parts = [
        '<div class="container-app-blurb">',
        '<p data-testid="container-app-status">'
        f"Status: {html.escape(obj.status)}</p>",
    ]
    if obj.error:
        parts.append(
            '<div class="text-red" data-testid="container-app-error">'
            f"{html.escape(obj.error)}</div>"
        )
    url = f"/containerapps/app/{quote(module, safe='')}/{quote(resource, safe='')}"  # noqa: E501
    parts.append(f'<a href="{url}" data-testid="container-app-open">Admin</a>')
    parts.append("</div>")
    return "".join(parts)


def _instance_blurb(
    obj: ContainerAppInstanceResource, module: str, resource: str
) -> str:
    """Render the module page summary for a container app instance."""
    parts = [
        '<div class="container-app-instance-blurb">',
        '<p data-testid="container-app-instance-status">'
        f"Status: {html.escape(obj.status)}</p>",
    ]
    if obj.app_module is not None:
        parts.append(
            '<p data-testid="container-app-instance-app">'
            f"App: {html.escape(obj.app_module)}:{html.escape(obj.app_resource or '')}"  # noqa: E501
            "</p>"
        )
    if obj.error:
        parts.append(
            '<div class="text-red" data-testid="container-app-instance-error">'
            f"{html.escape(obj.error)}</div>"
        )
    url = (
        f"/containerapps/instance/{quote(module, safe='')}"
        f"/{quote(resource, safe='')}"
    )
    parts.append(
        f'<a href="{url}" data-testid="container-app-instance-open">Admin</a>'
    )
    parts.append("</div>")
    return "".join(parts)


app_resource_type = resource_type_from_schema(
    resource_type=APP_RESOURCE_TYPE,
    title="Container App",
    icon="square-rounded-badge",
    schema=APP_SCHEMA,
    runtime_object_cls=ContainerAppResource,
    default=APP_DEFAULT,
    blurb=_app_blurb,
    create_page=_app_create_page,
    priority=APP_PRIORITY,
)

instance_resource_type = resource_type_from_schema(
    resource_type=INSTANCE_RESOURCE_TYPE,
    title="Container App Instance",
    icon="apps",
    schema=INSTANCE_SCHEMA,
    runtime_object_cls=ContainerAppInstanceResource,
    default=INSTANCE_DEFAULT,
    blurb=_instance_blurb,
    priority=INSTANCE_PRIORITY,
)
