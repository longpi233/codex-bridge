"""Resolve legacy entry point overrides when the facade is loaded by file path."""

from __future__ import annotations

from typing import Any, TypeVar
from weakref import WeakValueDictionary

T = TypeVar("T")
_facades: WeakValueDictionary[int, FacadeOverrides] = WeakValueDictionary()
_MISSING = object()


class FacadeOverrides:
    """Track assignments to a facade, even when it is absent from sys.modules."""

    def __init__(self, namespace: dict[str, Any]) -> None:
        self.namespace = namespace
        self.defaults = dict(namespace)
        _facades[id(self)] = self


def legacy_value(name: str, default: T) -> T:
    for facade in reversed(tuple(_facades.values())):
        value = facade.namespace.get(name, _MISSING)
        if value is not _MISSING and value is not default and value is not facade.defaults.get(name, _MISSING):
            return value
    return default


class LegacyState:
    """Read live module state while honoring assignments through the facade."""

    def __init__(self, namespace: dict[str, Any]) -> None:
        self._namespace = namespace

    def __getattr__(self, name: str) -> Any:
        try:
            default = self._namespace[name]
        except KeyError:
            raise AttributeError(name) from None
        return legacy_value(name, default)
