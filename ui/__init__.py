"""Lazy UI package exports to keep application startup fast."""
from importlib import import_module

_LAZY_EXPORTS = {
    "PharmacyMainWindow": "main_window",
    "NavigationBar": "navigation_bar",
}

__all__ = ["PharmacyMainWindow", "NavigationBar"]


def __getattr__(name: str):
    mod_name = _LAZY_EXPORTS.get(name)
    if mod_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod = import_module(f".{mod_name}", __name__)
    value = getattr(mod, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
