import tempfile
import unittest
from pathlib import Path

from mercury.consumers import (classify_process, parse_unit, scan_gateway_processes,
                               verify_no_consumer, verify_sole_consumer)

MERCURY_CMD = [
    f"{Path.home()}/.hermes/hermes-agent/venv/bin/python", "-B",
    f"{Path.home()}/mercury/hermes", "gateway", "run",
]
HERMES_CMD = [
    f"{Path.home()}/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3", "-I", "-c",
    f"import os, sys; sys.path.insert(0, '{Path.home()}/.hermes/hermes-agent'); ...",
    "gateway", "run",
]
MERCURY_CGROUP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/mercury-gateway.service\n"
HERMES_CGROUP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service\n"
MERCURY_ENV = f"HERMES_HOME={Path.home()}/.local/share/mercury/hermes-home\0MERCURY_CHAT_ENABLED=1\0"
HERMES_ENV = f"HERMES_HOME={Path.home()}/.hermes\0MERCURY_CHAT_ENABLED=\0"


def write_proc(root, pid, argv, cgroup, env):
    directory = Path(root) / str(pid)
    directory.mkdir(parents=True)
    (directory / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
    (directory / "cgroup").write_text(cgroup, encoding="utf-8")
    (directory / "environ").write_bytes(env.encode())


class GatewayConsumerDetectionTests(unittest.TestCase):
    def test_mercury_through_preserved_hermes_venv_is_not_old_hermes(self):
        """Regression for the failed cutover: Mercury's ExecStart uses the
        preserved Hermes venv interpreter but its script token/env/cgroup are
        Mercury's."""
        with tempfile.TemporaryDirectory() as tmp:
            write_proc(tmp, 869278, MERCURY_CMD, MERCURY_CGROUP, MERCURY_ENV)
            processes = scan_gateway_processes(tmp)
        self.assertEqual(len(processes), 1)
        proc = processes[0]
        self.assertEqual(proc.kind, "mercury")
        self.assertEqual(proc.unit, "mercury-gateway.service")
        self.assertEqual(proc.checkout, "mercury")
        check = verify_sole_consumer("mercury", processes,
                                     {"mercury-gateway.service": True, "hermes-gateway.service": False})
        self.assertTrue(check["ok"], check["errors"])

    def test_old_hermes_main_process_is_hermes_not_mercury(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proc(tmp, 869536, HERMES_CMD, HERMES_CGROUP, HERMES_ENV)
            processes = scan_gateway_processes(tmp)
        self.assertEqual(len(processes), 1)
        proc = processes[0]
        self.assertEqual(proc.kind, "hermes")
        self.assertEqual(proc.unit, "hermes-gateway.service")
        self.assertEqual(proc.checkout, "hermes")
        check = verify_sole_consumer("hermes", processes,
                                     {"mercury-gateway.service": False, "hermes-gateway.service": True})
        self.assertTrue(check["ok"], check["errors"])

    def test_genuine_duplicate_gateway_scenario_fails_strict_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proc(tmp, 101, HERMES_CMD, HERMES_CGROUP, HERMES_ENV)
            write_proc(tmp, 202, MERCURY_CMD, MERCURY_CGROUP, MERCURY_ENV)
            processes = scan_gateway_processes(tmp)
        self.assertEqual(sorted(p.kind for p in processes), ["hermes", "mercury"])
        both_active = {"mercury-gateway.service": True, "hermes-gateway.service": True}
        check = verify_sole_consumer("mercury", processes, both_active)
        self.assertFalse(check["ok"])
        joined = " ".join(check["errors"])
        self.assertIn("duplicate/other gateway processes present", joined)
        self.assertIn("other gateway service is active", joined)
        self.assertIn("expected exactly one gateway process total", joined)
        no_check = verify_no_consumer(processes, both_active)
        self.assertFalse(no_check["ok"])

    def test_two_mercury_processes_fail_strict_sole_consumer_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proc(tmp, 301, MERCURY_CMD, MERCURY_CGROUP, MERCURY_ENV)
            write_proc(tmp, 302, MERCURY_CMD, MERCURY_CGROUP, MERCURY_ENV)
            processes = scan_gateway_processes(tmp)
        check = verify_sole_consumer("mercury", processes,
                                     {"mercury-gateway.service": True, "hermes-gateway.service": False})
        self.assertFalse(check["ok"])
        self.assertIn("expected exactly one mercury gateway process, found 2", " ".join(check["errors"]))

    def test_service_state_mismatch_fails_even_with_one_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proc(tmp, 401, MERCURY_CMD, MERCURY_CGROUP, MERCURY_ENV)
            processes = scan_gateway_processes(tmp)
        # Hermes unit still active alongside Mercury's single process.
        check = verify_sole_consumer("mercury", processes,
                                     {"mercury-gateway.service": True, "hermes-gateway.service": True})
        self.assertFalse(check["ok"])
        self.assertIn("other gateway service is active", " ".join(check["errors"]))
        # Expected service inactive while process exists.
        check = verify_sole_consumer("mercury", processes,
                                     {"mercury-gateway.service": False, "hermes-gateway.service": False})
        self.assertFalse(check["ok"])
        self.assertIn("expected service is not active", " ".join(check["errors"]))

    def test_unattributable_or_conflicting_gateway_process_fails(self):
        generic = ["/usr/bin/python3", "-B", "/tmp/unknown/hermes", "gateway", "run"]
        with tempfile.TemporaryDirectory() as tmp:
            write_proc(tmp, 501, generic, "0::/user.slice/user-1000.service/app.slice/other.service\n", "")
            processes = scan_gateway_processes(tmp)
        self.assertEqual(processes[0].kind, "unknown")
        check = verify_sole_consumer("mercury", processes,
                                     {"mercury-gateway.service": True, "hermes-gateway.service": False})
        self.assertFalse(check["ok"])
        self.assertIn("unattributable gateway processes present", " ".join(check["errors"]))
        conflict = classify_process(
            502, [f"{Path.home()}/.hermes/hermes-agent/.hermes/bin/hermes", "gateway", "run"],
            MERCURY_CGROUP, {"HERMES_HOME": f"{Path.home()}/.hermes", "MERCURY_CHAT_ENABLED": ""})
        self.assertEqual(conflict.kind, "unknown")
        self.assertIn("conflicting signals", conflict.reason)

    def test_parse_unit_uses_innermost_service_segment(self):
        self.assertEqual(parse_unit(MERCURY_CGROUP), "mercury-gateway.service")
        self.assertEqual(parse_unit("0::/user.slice/user-1000.slice/user@1000.service/app.slice/mercury-gateway.service"),
                         "mercury-gateway.service")
        self.assertEqual(parse_unit("0::/user.slice/user-1000.slice/session-3.scope"), None)


if __name__ == "__main__":
    unittest.main()
