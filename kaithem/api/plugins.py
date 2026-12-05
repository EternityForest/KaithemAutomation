from typing import TypeVar

from kaithem.src import plugin_system

T = TypeVar("T", bound=plugin_system.BasePluginInterface)


class PluginInterface(plugin_system.BasePluginInterface):
    priority: int = -1
    service: str = ""

    @classmethod
    def get_providers(cls: type[T]) -> list[T]:
        """Returns a list of objects that provide this class's service"""
        return get_providers(cls.service)


def register_plugin_interface(cls: type[PluginInterface]):
    """Register a class as a plugin interface"""
    if not cls.service:
        raise ValueError("PluginInterface must have a service name")
    plugin_system.interfaces[cls.service] = cls


def get_providers(
    service: str,
) -> list[plugin_system.BasePluginInterface]:
    """
    Returns a list of modules that provide the named service,
    as defined in the plugin_metadata.

    Low level, instead use you should use the PluginInterface subclass's
    get_providers()
    """
    return plugin_system.get_providers(service)


def register_provider(
    service: str,
    provider: plugin_system.BasePluginInterface,
    priority: float | None = None,
) -> None:
    """Register an object that provides the named service.

    Providers are returned highest-priority first by :func:`get_providers`.
    When ``priority`` is omitted the provider's own ``priority`` attribute
    is used.
    """
    if not service:
        raise ValueError("A provider must name a service")
    if priority is None:
        priority = getattr(provider, "priority", 0)
    entries = plugin_system.providers.setdefault(service, [])
    entries.append((priority, provider))
    entries.sort(key=lambda entry: entry[0], reverse=True)
