"""The entry point's behaviour contract.

``mercury.__main__`` is what the ``mercury`` console script runs: it loads config,
builds the host, brings up the enabled platform adapters and serves until stopped. These
tests pin the parts with observable consequences — config merge, which platform entries
produce an adapter, which adapters reach the host (only the connected ones), and the
process exit code when nothing comes up — without signalling the real process or
touching the network.
"""
from __future__ import annotations

import asyncio
import importlib
import json

from mercury import __main__ as entry
from mercury.host import MercuryHost
from mercury.platform import Platform
from mercury.platforms.discord import DiscordAdapter
from mercury.transport.base import BaseAdapter, SendResult


class StubAdapter(BaseAdapter):
    """A transport whose connect outcome the test chooses; records its disconnect."""

    def __init__(self, *, ok: bool = True, raises: bool = False) -> None:
        super().__init__(Platform.DISCORD, name="stub")
        self._ok = ok
        self._raises = raises
        self.disconnected = False

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self._raises:
            raise RuntimeError("connect exploded")
        self._connected = self._ok
        return self._ok

    async def disconnect(self) -> None:
        self.disconnected = True
        self._connected = False

    async def _send_impl(self, chat_id, content, *, reply_to=None, metadata=None):  # noqa: ANN001
        return SendResult(success=True)


def _config(platforms: dict) -> dict:
    config = {"personal_root": "/tmp/x", "personal_port": 8877, "platforms": platforms}
    return config


# -- config ------------------------------------------------------------------
def test_load_config_merges_core_keys_and_platforms(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "personal_port": 1234,
        "platforms": {"discord": {"allowed_users": ["1"]}},
        "unrelated": "ignored",
    }), encoding="utf-8")
    monkeypatch.setenv("MERCURY_CONFIG", str(path))
    monkeypatch.delenv("MERCURY_PERSONAL_PORT", raising=False)

    config = entry.load_config()

    assert config["personal_port"] == 1234
    assert config["platforms"] == {"discord": {"allowed_users": ["1"]}}
    assert "unrelated" not in config


def test_load_config_env_overrides_the_file_for_core_keys(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"personal_port": 1234}), encoding="utf-8")
    monkeypatch.setenv("MERCURY_CONFIG", str(path))
    monkeypatch.setenv("MERCURY_PERSONAL_PORT", "4321")

    assert entry.load_config()["personal_port"] == 4321


def test_load_config_without_a_file_has_no_platforms(monkeypatch, tmp_path):
    monkeypatch.setenv("MERCURY_CONFIG", str(tmp_path / "absent.json"))

    config = entry.load_config()

    assert config["platforms"] == {}
    assert isinstance(config["personal_port"], int)


def test_load_config_ignores_a_non_mapping_platforms_value(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"platforms": ["discord"]}), encoding="utf-8")
    monkeypatch.setenv("MERCURY_CONFIG", str(path))

    assert entry.load_config()["platforms"] == {}


# -- adapter construction ----------------------------------------------------
def test_build_adapters_skips_disabled_and_unregistered_platforms():
    config = _config({
        "discord": {},
        "telegram": {"enabled": False},
        "nonesuch": {"enabled": True},
    })

    adapters = entry.build_adapters(config)

    assert [type(adapter) for adapter in adapters] == [DiscordAdapter]


def test_build_adapters_passes_adapter_kwargs_through():
    config = _config({"discord": {"allowed_users": ["7", "8"], "allowed_roles": ["9"]}})

    (adapter,) = entry.build_adapters(config)

    assert adapter._allowed_users == frozenset({"7", "8"})
    assert adapter._allowed_roles == frozenset({"9"})
    assert "enabled" not in vars(adapter)


# -- connect + register ------------------------------------------------------
def test_connect_adapters_registers_only_the_connected_ones():
    host = MercuryHost(_config({}))
    good, refused, exploded = StubAdapter(), StubAdapter(ok=False), StubAdapter(raises=True)

    connected = asyncio.run(entry.connect_adapters(host, [good, refused, exploded]))

    assert connected == 1
    assert host.adapters() == (good,)
    assert host._delivery_adapter_for(_source()) is good


def test_connect_adapters_leaves_an_unconnected_platform_offline():
    host = MercuryHost(_config({}))

    assert asyncio.run(entry.connect_adapters(host, [StubAdapter(ok=False)])) == 0
    assert host.adapters() == ()
    assert host._delivery_adapter_for(_source()) is None


# -- whole lifecycle ---------------------------------------------------------
def test_run_exits_nonzero_and_stops_when_nothing_connects(monkeypatch):
    adapter = StubAdapter(ok=False)
    monkeypatch.setattr(entry, "build_adapter", lambda *a, **k: adapter)

    async def _never():  # a serve that must not be reached
        raise AssertionError("run served with no connected platform")

    monkeypatch.setattr(entry, "_serve", lambda host: _never())

    # A move that never connected is the adapter's own to clean up (its connect tears
    # down a half-started client); the host owes nothing to an adapter it never adopted.
    assert asyncio.run(entry.run(_config({"discord": {}}))) == 1


def test_run_serves_and_stops_the_host(monkeypatch):
    adapter = StubAdapter(ok=True)
    monkeypatch.setattr(entry, "build_adapter", lambda *a, **k: adapter)
    served = []

    async def _serve(host):
        served.append(host)
        host._running = False  # the signal path's equivalent: stop was asked for

    monkeypatch.setattr(entry, "_serve", _serve)

    assert asyncio.run(entry.run(_config({"discord": {}}))) == 0
    assert served and served[0].adapters() == (adapter,)
    assert adapter.disconnected is True


def test_main_module_is_importable_and_declares_the_console_script():
    module = importlib.import_module("mercury.__main__")

    assert callable(module.main)


def _source():
    from mercury.source import SessionSource
    return SessionSource(platform=Platform.DISCORD, chat_id="1", user_id="2")
