"""Resolve a routed Control Room turn's upstream from its registry provider store.

A host-signed turn that names a core registry id and one of that registry's
endpoint ids is routed *inside* the tool proxy: the proxy reads the registry's
own provider store (`<data_root>/openai-compatible.json`, written by Control
Room, never by Mercury) and posts the turn to that provider's base URL with
that provider's key. The store is read-only here, is never logged, and is never
returned to any client or model.

No route field means a personal (non-registry) card, which keeps the default
upstream unchanged. A named route must resolve: an unknown registry or
endpoint, an unreadable or malformed store, a missing base URL or key, an
unusable URL, or a route that points back at this proxy is an explicit
:class:`CoreRouteError`. A routed turn never falls back to the default upstream.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from . import cores

STORE_NAME = "openai-compatible.json"
# Hosts that reach this machine's own loopback; a route that resolves to one of them on the
# proxy's own port would post the turn back into Mercury, so it is refused.
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class CoreRouteError(RuntimeError):
    """A routed turn that cannot be resolved, refused explicitly instead of being collapsed."""


def registry_roots():
    """The configured registry id -> data-root map for routed turns.

    ``MERCURY_CORE_ROUTE_REGISTRIES`` is a JSON object ``{"main": "/abs/data/root"}`` when set;
    otherwise the single registry Mercury already knows about (its own core config) is used.
    """
    raw = os.environ.get("MERCURY_CORE_ROUTE_REGISTRIES")
    if raw:
        try:
            data = json.loads(raw)
        except ValueError as error:
            raise CoreRouteError(
                f"MERCURY_CORE_ROUTE_REGISTRIES is not valid JSON: {error}")
        if not isinstance(data, dict):
            raise CoreRouteError("MERCURY_CORE_ROUTE_REGISTRIES is not a JSON object.")
        return {str(key): Path(str(value)) for key, value in data.items()}
    config = cores.load_core_config()
    return {str(config["registry_id"]): Path(str(config["registry_root"]))}


def fingerprint(base_url):
    """The sha256 hex of a trusted upstream base URL, identical to the host's binding.

    Control Room signs this value into the turn identity; a routed turn is posted only to the
    endpoint whose fingerprint the host signed, so a registry that was edited between signing and
    posting cannot redirect the turn to a different upstream.
    """
    return hashlib.sha256(base_url.rstrip("/").encode("utf-8")).hexdigest()


def credentials(registry, endpoint, *, proxy_port=None):
    """The ``(base_url, api_key)`` for one registry endpoint, or raise :class:`CoreRouteError`.

    *proxy_port* is this proxy's own listening port; when given, a route that resolves to a
    loopback host on that port is refused, so a turn cannot be posted back into Mercury.
    """
    root = registry_roots().get(registry)
    if root is None:
        raise CoreRouteError(f"Core registry {registry!r} is not configured for routing.")

    store = root / STORE_NAME
    try:
        data = json.loads(store.read_text(encoding="utf-8"))
    except OSError:
        raise CoreRouteError(
            f"The provider store for core registry {registry!r} is unreadable.")
    except ValueError:
        raise CoreRouteError(
            f"The provider store for core registry {registry!r} is malformed.")
    providers = data.get("providers") if isinstance(data, dict) else None
    if not isinstance(providers, dict):
        raise CoreRouteError(
            f"The provider store for core registry {registry!r} is malformed.")

    provider = providers.get(endpoint)
    if not isinstance(provider, dict):
        raise CoreRouteError(f"Core endpoint {endpoint!r} is not a saved provider in registry "
                             f"{registry!r}.")

    base_url = str(provider.get("base_url") or "").rstrip("/")
    api_key = provider.get("api_key")
    if not base_url:
        raise CoreRouteError(f"Core endpoint {endpoint!r} in registry {registry!r} has no base "
                             "URL.")
    if not isinstance(api_key, str) or not api_key:
        raise CoreRouteError(f"Core endpoint {endpoint!r} in registry {registry!r} has no saved "
                             "API key.")

    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CoreRouteError(f"Core endpoint {endpoint!r} in registry {registry!r} has an "
                             "unusable base URL.")
    if proxy_port is not None:
        try:
            port = parts.port
        except ValueError:
            port = None
        if port is not None and port == int(proxy_port) and parts.hostname in LOOPBACK_HOSTS:
            raise CoreRouteError(f"Core endpoint {endpoint!r} in registry {registry!r} resolves "
                                 "to this proxy's own address; refusing to route a turn back "
                                 "into Mercury.")
    return base_url, api_key
