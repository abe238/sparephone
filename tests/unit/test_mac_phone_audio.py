"""bin/mac-phone: the line-check commands and the fault-injection arming flag (work package 7). A recorder replaces the
Python interpreter; nothing here starts a service, opens USB or runs a real client."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.unit.test_mac_phone import FLAG, SCRIPT, KitCase, run_on_pty  # noqa: E402

FAULT_ENV = "SPAREPHONE_BUMBLE_FAULT_INJECTION"


class FaultInjectionArming(KitCase):
    def daemon_env(self, args, **extra):
        rc, text = run_on_pty(["start", FLAG, *args], self.env(**extra))
        self.assertEqual(rc, 0, text)
        return self.records()[3][1], text

    def test_the_variable_exists_for_the_daemon_only_with_the_flag(self):
        env, text = self.daemon_env([])
        self.assertNotIn(FAULT_ENV, env)
        self.assertNotIn("fault-injection", text)

    def test_a_stray_variable_in_the_shell_is_cleared_without_the_flag(self):
        env, _ = self.daemon_env([], **{FAULT_ENV: "1"})
        self.assertNotIn(FAULT_ENV, env)

    def test_the_flag_arms_it_for_the_daemon_and_warns_loudly_and_never_for_the_helper_steps(self):
        env, text = self.daemon_env(["--allow-fault-injection"])
        self.assertEqual(env[FAULT_ENV], "1")
        self.assertIn("--allow-fault-injection", text)
        for _, helper in self.records()[:3]:
            self.assertNotIn(FAULT_ENV, helper)

    def test_the_flag_works_beside_no_hidden_hold(self):
        env, _ = self.daemon_env(["--no-hidden-hold", "--allow-fault-injection"])
        self.assertEqual((env[FAULT_ENV], env["SPAREPHONE_BUMBLE_HIDDEN_HOLD"]), ("1", "0"))


class LineCheckCommands(KitCase):
    def run_cmd(self, *args):
        return subprocess.run(["sh", str(SCRIPT), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=self.env(), cwd=ROOT)

    def test_rx_and_tx_run_the_module_with_the_probes_python(self):
        for which in ("rx", "tx"):
            self.log.unlink(missing_ok=True)
            self.assertEqual(self.run_cmd("linecheck", which).returncode, 0)
            self.assertEqual([a for a, _ in self.records()], [f"-B -m sparephone.linecheck {which}"])

    def test_anything_else_is_a_usage_error_and_runs_nothing(self):
        for args in (("linecheck",), ("linecheck", "both"), ("linecheck", "rx", "tx")):
            done = self.run_cmd(*args)
            self.assertEqual(done.returncode, 2, args)
            self.assertEqual(self.records(), [])

    def test_the_injection_client_gets_its_arguments_unchanged(self):
        self.assertEqual(self.run_cmd("inject-usb-fault", "--i-understand-this-hangs-up-the-call").returncode, 0)
        self.assertEqual([a for a, _ in self.records()],
                         ["-B -m sparephone.linecheck inject-usb-fault --i-understand-this-hangs-up-the-call"])


if __name__ == "__main__":
    unittest.main()
