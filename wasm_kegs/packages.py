import json
import math
import os
import threading
import tomllib
import zipfile
from typing import Any, TypedDict

_local = threading.local()


def get_package_store():
    if not hasattr(_local, "store"):
        raise RuntimeError("PackageStore not in use")
    if not _local.store:
        raise RuntimeError("PackageStore not in use")
    return _local.store


def parse_plugin_name(plugin: str) -> tuple[str, str]:
    x = plugin.split(":")

    plugin = x[-1]
    package = ":".join(x[:-1])

    return package, plugin


class PluginParameterDefinition(TypedDict):
    name: str
    type: str
    title: str
    description: str
    default: str | float


PARAMETER_TYPES = frozenset({"string", "number"})


def validate_parameter_definitions(
    parameters: Any,
) -> list[dict[str, Any]]:
    """Validate ``[[plugins.parameters]]`` entries from keg.toml.

    Each definition must have a unique ``name``, a ``type`` of
    ``"string"`` or ``"number"``, and a ``default`` matching that type.
    ``title`` defaults to the name and ``description`` to "".
    """
    if parameters is None:
        return []

    if not isinstance(parameters, list):
        raise ValueError("Plugin parameters must be a list of tables")

    validated: list[dict[str, Any]] = []
    seen: set[str] = set()

    for parameter in parameters:
        if not isinstance(parameter, dict):
            raise ValueError("Plugin parameter must be a table")

        name = parameter.get("name")
        param_type = parameter.get("type")

        if not isinstance(name, str) or not name:
            raise ValueError("Plugin parameter must have a name")
        if name in seen:
            raise ValueError(f"Duplicate plugin parameter: {name}")
        seen.add(name)

        if param_type not in PARAMETER_TYPES:
            raise ValueError(
                f"Parameter {name}: type must be one of "
                f"{sorted(PARAMETER_TYPES)}, got {param_type!r}"
            )

        if "default" not in parameter:
            raise ValueError(f"Parameter {name}: missing default")

        default = parameter["default"]
        if param_type == "number":
            if isinstance(default, bool) or not isinstance(
                default, (int, float)
            ):
                raise ValueError(f"Parameter {name}: default must be a number")
            default = float(default)
            if not math.isfinite(default):
                raise ValueError(f"Parameter {name}: default must be finite")
        elif not isinstance(default, str):
            raise ValueError(f"Parameter {name}: default must be a string")

        title = parameter.get("title", name)
        description = parameter.get("description", "")
        if not isinstance(title, str):
            raise ValueError(f"Parameter {name}: title must be a string")
        if not isinstance(description, str):
            raise ValueError(
                f"Parameter {name}: description must be a string"
            )

        validated.append(
            {
                "name": name,
                "type": param_type,
                "title": title,
                "description": description,
                "default": default,
            }
        )

    return validated


def normalize_plugin_config(
    config: dict[str, Any] | None, parameters: Any
) -> dict[str, Any]:
    """Fill defaults and coerce values for typed plugin parameters.

    Unknown config keys are preserved so older cues carrying obsolete
    keys keep loading; only declared parameters are validated.
    """
    validated = validate_parameter_definitions(parameters)
    normalized: dict[str, Any] = dict(config or {})

    for parameter in validated:
        name = parameter["name"]

        if name not in normalized:
            normalized[name] = parameter["default"]
            continue

        value = normalized[name]
        if parameter["type"] == "number":
            if isinstance(value, bool):
                raise ValueError(f"Parameter {name} must be a number")
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError(
                    f"Parameter {name} must be a number, got {value!r}"
                ) from None
            if not math.isfinite(number):
                raise ValueError(f"Parameter {name} must be a finite number")
            normalized[name] = number
        elif not isinstance(value, str):
            raise ValueError(f"Parameter {name} must be a string")

    return normalized


def plugin_parameters_to_schema(parameters: Any) -> dict[str, Any]:
    """Build the JSON Schema served to config editors from parameters."""
    properties: dict[str, Any] = {}

    for parameter in validate_parameter_definitions(parameters):
        prop: dict[str, Any] = {
            "type": parameter["type"],
            "title": parameter["title"],
            "default": parameter["default"],
        }
        if parameter["description"]:
            prop["description"] = parameter["description"]
        properties[parameter["name"]] = prop

    return {"type": "object", "properties": properties}



default_package_store_dir = os.environ.get(
    "WASM_KEGS_PACKAGE_STORE_DIR",
    os.path.expandvars("$XDG_DATA_HOME/wasm-kegs/packages"),
)


class PackageStore:
    def __init__(self, paths: list[str] = [default_package_store_dir]):
        """Path must be the package store directory"""
        for path in paths:
            p = os.path.expanduser(path)
            os.makedirs(p, exist_ok=True)

        self.paths = paths

    def list_by_type(
        self, typ: str, include_schemas: bool = False
    ) -> list[dict[str, Any]]:
        discovered: list[dict[str, Any]] = []

        for i in self.paths:
            for package_path in os.listdir(i):
                if package_path.startswith("."):
                    continue

                package_path = os.path.join(i, package_path)

                if not os.path.isdir(package_path):
                    continue

                with open(os.path.join(package_path, "keg.toml"), "rb") as f:
                    keg = tomllib.load(f)

                for plugin in keg["plugins"]:
                    if plugin["type"] == typ:
                        plugin["package"] = keg["keg"]["name"]
                        plugin["full_name"] = (
                            f"{plugin['package']}:{plugin['name']}"
                        )
                        if include_schemas:
                            plugin["schema"] = self.get_plugin_schema(
                                plugin["full_name"]
                            )
                        discovered.append(plugin)

        return discovered

    def __enter__(self):
        if hasattr(_local, "store") and _local.store:
            raise RuntimeError("PackageStore already in use")
        _local.store = self
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        _local.store = None

    def ensure_package(self, package: str) -> str:
        if not package:
            raise ValueError("No package specified")

        if os.path.isdir(package):
            return package

        for p in self.paths:
            path = os.path.join(p, package)
            if os.path.exists(path):
                return path

        if package.endswith(".keg"):
            path = os.path.join(
                os.path.dirname(package),
                "cache",
                os.path.basename(package)[:-4],
            )

            if os.path.exists(path):
                print(f"Using cached package {path}")
                return path

            print(f"Extracting {package} to {path}")

            zipfile.ZipFile(package).extractall(path + "~")
            os.rename(path + "~", path)

            return path

        raise RuntimeError(f"Could not find package {package}")

    def _get_plugin_entry(
        self, plugin: str
    ) -> tuple[str, dict[str, Any]]:
        package, plugin_name = parse_plugin_name(plugin)
        packagedir = self.ensure_package(package)

        with open(os.path.join(packagedir, "keg.toml"), "rb") as f:
            manifest = tomllib.load(f)

        for entry in manifest["plugins"]:
            if entry["name"] == plugin_name:
                plugin_dir = os.path.join(
                    packagedir, entry.get("path", "plugins/" + entry["name"])
                )
                return plugin_dir, entry

        raise RuntimeError(f"Plugin {plugin_name} not found in keg.toml")

    def get_plugin_parameters(self, plugin: str) -> list[dict[str, Any]]:
        _, entry = self._get_plugin_entry(plugin)
        return validate_parameter_definitions(entry.get("parameters"))

    def get_plugin_schema(self, plugin) -> dict[str, Any]:
        plugin_dir, entry = self._get_plugin_entry(plugin)

        schema: dict[str, Any] = {}
        schema_path = os.path.join(plugin_dir, "schema.json")
        if os.path.exists(schema_path):
            with open(schema_path, "rb") as f:
                schema = json.load(f)

        if entry.get("parameters") is None:
            return schema

        generated = plugin_parameters_to_schema(entry["parameters"])
        properties = {
            **schema.get("properties", {}),
            **generated["properties"],
        }
        return {**schema, **generated, "properties": properties}

    def find_plugin(self, plugin) -> str:
        plugin_dir, _ = self._get_plugin_entry(plugin)
        return plugin_dir
