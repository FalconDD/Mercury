"""Mercury core-route resolution from a registry's own provider store.

Run with scripts/run_tests.sh tests/test_mercury_core_routes.py.

A routed Control Room turn names a core registry id and one of that registry's endpoint ids; the
proxy resolves ``(base_url, api_key)`` from the registry's read-only
``openai-compatible.json`` and fails explicitly when the route cannot be resolved. These tests
drive the real :mod:`mercury.core_routes` over a temporary store, with no network.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mercury import core_routes


class RegistryRootsTest(unittest.TestCase):
    def test_the_env_map_wins(self):
        configured = {"MERCURY_CORE_ROUTE_REGISTRIES":
                      json.dumps({"main": "/tmp/one", "other": "/tmp/two"})}
        with patch.dict(os.environ, configured):
            roots = core_routes.registry_roots()
        self.assertEqual(roots, {"main": Path("/tmp/one"), "other": Path("/tmp/two")})

    def test_the_core_config_is_the_default(self):
        config = {"registry_id": "main", "registry_root": "/tmp/registry"}
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(core_routes.cores, "load_core_config", return_value=config):
            roots = core_routes.registry_roots()
        self.assertEqual(roots, {"main": Path("/tmp/registry")})

    def test_a_malformed_env_map_is_an_explicit_error(self):
        with patch.dict(os.environ, {"MERCURY_CORE_ROUTE_REGISTRIES": "{"}):
            with self.assertRaises(core_routes.CoreRouteError):
                core_routes.registry_roots()

    def test_a_non_object_env_map_is_an_explicit_error(self):
        with patch.dict(os.environ, {"MERCURY_CORE_ROUTE_REGISTRIES": '["main"]'}):
            with self.assertRaises(core_routes.CoreRouteError):
                core_routes.registry_roots()


class FingerprintTest(unittest.TestCase):
    def test_the_fingerprint_is_the_sha256_hex_of_the_base_url(self):
        import hashlib
        self.assertEqual(core_routes.fingerprint("https://api.deepseek.com/v1"),
                         hashlib.sha256(b"https://api.deepseek.com/v1").hexdigest())

    def test_a_trailing_slash_is_stripped_before_hashing(self):
        # Both ends compute the fingerprint the same way, so a store that saved the URL with a
        # trailing slash still settles the same value the host signed.
        self.assertEqual(core_routes.fingerprint("https://api.deepseek.com/v1/"),
                         core_routes.fingerprint("https://api.deepseek.com/v1"))


class CredentialsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = patch.dict(os.environ,
                             {"MERCURY_CORE_ROUTE_REGISTRIES": json.dumps({"main": str(self.root)})})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _store(self, providers):
        (self.root / "openai-compatible.json").write_text(
            json.dumps({"version": 2, "providers": providers}), encoding="utf-8")

    def test_a_provider_resolves_to_its_base_url_and_key(self):
        self._store({"a" * 32: {"name": "DeepSeek", "base_url": "https://api.deepseek.com/v1/",
                                "api_key": "sk-deepseek", "models": ["deepseek-v4"]}})

        self.assertEqual(core_routes.credentials("main", "a" * 32),
                         ("https://api.deepseek.com/v1", "sk-deepseek"))

    def test_two_providers_with_the_same_model_id_stay_distinct(self):
        self._store({
            "a" * 32: {"name": "Local", "base_url": "http://127.0.0.1:18081/v1",
                       "api_key": "key-local", "models": ["shared-model"]},
            "b" * 32: {"name": "Direct", "base_url": "https://api.deepseek.com/v1",
                       "api_key": "key-direct", "models": ["shared-model"]},
        })

        self.assertEqual(core_routes.credentials("main", "a" * 32),
                         ("http://127.0.0.1:18081/v1", "key-local"))
        self.assertEqual(core_routes.credentials("main", "b" * 32),
                         ("https://api.deepseek.com/v1", "key-direct"))

    def test_the_store_is_read_only(self):
        self._store({"a" * 32: {"base_url": "http://127.0.0.1:18081/v1", "api_key": "k"}})
        path = self.root / "openai-compatible.json"
        before = path.read_bytes()

        core_routes.credentials("main", "a" * 32)

        self.assertEqual(path.read_bytes(), before)

    def test_an_unknown_registry_names_the_registry(self):
        with self.assertRaises(core_routes.CoreRouteError) as caught:
            core_routes.credentials("ghost", "a" * 32)
        self.assertIn("ghost", str(caught.exception))

    def test_an_unknown_endpoint_names_the_endpoint(self):
        self._store({})
        with self.assertRaises(core_routes.CoreRouteError) as caught:
            core_routes.credentials("main", "c" * 32)
        self.assertIn("not a saved provider", str(caught.exception))

    def test_a_missing_store_is_an_explicit_error(self):
        with self.assertRaises(core_routes.CoreRouteError):
            core_routes.credentials("main", "a" * 32)

    def test_a_malformed_store_is_an_explicit_error(self):
        (self.root / "openai-compatible.json").write_text("not json", encoding="utf-8")
        with self.assertRaises(core_routes.CoreRouteError):
            core_routes.credentials("main", "a" * 32)

    def test_a_store_without_providers_is_an_explicit_error(self):
        (self.root / "openai-compatible.json").write_text(
            json.dumps({"version": 2}), encoding="utf-8")
        with self.assertRaises(core_routes.CoreRouteError):
            core_routes.credentials("main", "a" * 32)

    def test_a_missing_key_is_an_explicit_error(self):
        self._store({"a" * 32: {"base_url": "http://127.0.0.1:18081/v1", "api_key": ""}})
        with self.assertRaises(core_routes.CoreRouteError) as caught:
            core_routes.credentials("main", "a" * 32)
        self.assertIn("API key", str(caught.exception))

    def test_an_empty_base_url_is_an_explicit_error(self):
        self._store({"a" * 32: {"base_url": "", "api_key": "k"}})
        with self.assertRaises(core_routes.CoreRouteError) as caught:
            core_routes.credentials("main", "a" * 32)
        self.assertIn("base", str(caught.exception).lower())

    def test_a_non_http_url_is_an_explicit_error(self):
        self._store({"a" * 32: {"base_url": "ftp://example.com/v1", "api_key": "k"}})
        with self.assertRaises(core_routes.CoreRouteError):
            core_routes.credentials("main", "a" * 32)

    def test_an_url_without_a_host_is_an_explicit_error(self):
        self._store({"a" * 32: {"base_url": "http:///v1", "api_key": "k"}})
        with self.assertRaises(core_routes.CoreRouteError):
            core_routes.credentials("main", "a" * 32)

    def test_a_loopback_route_on_the_proxy_port_is_refused(self):
        self._store({"a" * 32: {"base_url": "http://127.0.0.1:8878/v1", "api_key": "k"}})
        with self.assertRaises(core_routes.CoreRouteError) as caught:
            core_routes.credentials("main", "a" * 32, proxy_port=8878)
        self.assertIn("proxy", str(caught.exception))

    def test_a_loopback_route_on_another_port_is_allowed(self):
        self._store({"a" * 32: {"base_url": "http://127.0.0.1:18081/v1", "api_key": "k"}})
        self.assertEqual(core_routes.credentials("main", "a" * 32, proxy_port=8878),
                         ("http://127.0.0.1:18081/v1", "k"))

    def test_a_route_with_no_proxy_port_is_never_refused_as_loopback(self):
        self._store({"a" * 32: {"base_url": "http://localhost:8878/v1", "api_key": "k"}})
        self.assertEqual(core_routes.credentials("main", "a" * 32),
                         ("http://localhost:8878/v1", "k"))


if __name__ == "__main__":
    unittest.main()
