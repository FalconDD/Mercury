import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mercury import proxy


class MercuryIsolationTests(unittest.TestCase):
    def test_housekeeping_curator_is_inert_under_mercury_flag(self):
        import gateway.run as run_module
        import hermes_cli.plugins_idle_tasks as idle

        called = []
        old = os.environ.get("MERCURY_CHAT_ENABLED")
        os.environ["MERCURY_CHAT_ENABLED"] = "1"
        try:
            with mock.patch.object(idle, "run_idle_jobs", side_effect=lambda *a, **k: called.append(1)):
                run_module._housekeeping_curator()
        finally:
            if old is None:
                os.environ.pop("MERCURY_CHAT_ENABLED", None)
            else:
                os.environ["MERCURY_CHAT_ENABLED"] = old
        self.assertEqual(called, [])

    def test_default_soul_is_not_seeded_under_mercury_flag(self):
        from hermes_cli.config import _ensure_default_soul_md
        old = os.environ.get("MERCURY_CHAT_ENABLED")
        os.environ["MERCURY_CHAT_ENABLED"] = "1"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                _ensure_default_soul_md(home)
                self.assertFalse((home / "SOUL.md").exists())
        finally:
            if old is None:
                os.environ.pop("MERCURY_CHAT_ENABLED", None)
            else:
                os.environ["MERCURY_CHAT_ENABLED"] = old

    def test_proxy_prefers_mercury_owned_upstream_env_over_legacy_hermes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            hermes = base / ".hermes"
            hermes.mkdir()
            (hermes / ".env").write_text("OPENROUTER_API_KEY=legacy-key\n", encoding="utf-8")
            mercury_env = base / "upstream.env"
            mercury_env.write_text("OPENROUTER_API_KEY=mercury-key\n", encoding="utf-8")
            old_env = os.environ.pop("MERCURY_UPSTREAM_API_KEY", None)
            try:
                with mock.patch.object(proxy, "HOME", base), mock.patch.object(proxy, "UPSTREAM_ENV", mercury_env):
                    self.assertEqual(proxy.upstream_key(), "mercury-key")
                    mercury_env.unlink()
                    self.assertEqual(proxy.upstream_key(), "legacy-key")
            finally:
                if old_env is not None:
                    os.environ["MERCURY_UPSTREAM_API_KEY"] = old_env

    def test_gateway_unit_is_prepared_but_not_started(self):
        unit = Path("/home/aomukai/.config/systemd/user/mercury-gateway.service")
        if not unit.is_file():
            self.skipTest("Mercury gateway unit not installed yet")
        text = unit.read_text(encoding="utf-8")
        self.assertIn("MERCURY_CHAT_ENABLED=1", text)
        self.assertIn("HERMES_HOME=/home/aomukai/.local/share/mercury/hermes-home", text)
        # The unit runs the gateway from the Mercury checkout on its own runtime home's
        # Python; be1220f5588 replaced the old `<checkout>/hermes` launcher, so the unit no
        # longer names that script and instead puts the checkout on sys.path and runs the
        # gateway entry module (deploy/mercury-gateway.service).
        self.assertIn("sys.path.insert(0, '/home/aomukai/mercury')", text)
        self.assertIn('"gateway" "run"', text)


if __name__ == "__main__":
    unittest.main()
