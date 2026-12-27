"""Mercury's messenger adapters and their static registry.

Hermes discovers platform adapters from a runtime plugin registry
(``gateway.config.Platform._missing_`` resolved a plugin's platform name at call
time). Mercury ships its adapters with the application, so the registry is a plain
static table: an adapter package calls :func:`register` at import, and
``mercury/platforms/__init__.py`` imports the supported packages once, at the end of
this module, so importing ``mercury.platforms`` makes every supported adapter
available.

An adapter is keyed by its ``mercury.platform.Platform``. ``build_adapter`` is the
single construction point the host uses; it never guesses a class from a string.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from ..platform import Platform
from ..transport.base import BaseAdapter

logger = logging.getLogger(__name__)

# platform value ("discord", ...) -> adapter class. An adapter module registers its
# class here on import; the table is the one authority the host builds from.
_REGISTRY: dict[str, type[BaseAdapter]] = {}


def register(platform: Platform, adapter_cls: type[BaseAdapter]) -> type[BaseAdapter]:
    """Register *adapter_cls* for *platform*; returns the class (decorator-friendly).

    Registering the same platform twice with a different class is a programming
    error (two adapters claim one messenger), so it fails loudly rather than letting
    an import order silently win.
    """
    key = str(platform)
    existing = _REGISTRY.get(key)
    if existing is not None and existing is not adapter_cls:
        raise RuntimeError(f"adapter for {key} already registered as {existing.__name__}")
    _REGISTRY[key] = adapter_cls
    return adapter_cls


def adapter_class(platform: Platform | str) -> Optional[type[BaseAdapter]]:
    """The registered adapter class for a platform, or None when unsupported."""
    return _REGISTRY.get(str(platform))


def supported_platforms() -> tuple[str, ...]:
    """Every platform with a registered adapter, sorted for stable output."""
    return tuple(sorted(_REGISTRY))


def build_adapter(platform: Platform | str, **kwargs: Any) -> BaseAdapter:
    """Construct the adapter for *platform*; raise when none is registered."""
    adapter_cls = adapter_class(platform)
    if adapter_cls is None:
        raise ValueError(f"no Mercury adapter is registered for platform {str(platform)!r}")
    return adapter_cls(platform=Platform(str(platform)), **kwargs)


# Import the shipped adapter packages so their ``register`` calls run. Each import
# is guarded to its own package; a missing optional dependency in one adapter must
# not take the others down, but it is logged so the gap is visible.
def _load_builtin_adapters() -> None:
    for module in ("mercury.platforms.discord", "mercury.platforms.messaging"):
        try:
            __import__(module)
        except ImportError:
            logger.warning("Mercury adapter %s is unavailable (missing dependency)", module,
                           exc_info=True)


_load_builtin_adapters()
