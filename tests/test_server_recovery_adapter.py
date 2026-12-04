"""Regression tests for the generic independent server recovery adapter."""

import os
import pathlib
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).parents[1]
SOURCE = ROOT / "deploy/adapters/server-recovery/noticeplace-server-recovery.sh"


class RecoveryAdapterTests(unittest.TestCase):
    def run_case(self, state, enabled="enabled", host="roomhacker-server-100", maintenance=False):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td)
            calls = path / "calls"
            ssh = path / "ssh"
            ssh.write_text(
                "#!/bin/sh\n"
                "bash -s -- \"$FAKE_EXPECTED_HOST\" \"$FAKE_UNIT\" \"$FAKE_MAINTENANCE\" \"$FAKE_LOCK\"\n"
            )
            systemctl = path / "systemctl"
            systemctl.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "is-enabled) echo \"$FAKE_ENABLED\" ;;\n"
                "show) echo \"$FAKE_STATE\" ;;\n"
                "start) printf '%s\\n' \"$*\" >> \"$CALLS\" ;;\n"
                "*) exit 7 ;;\nesac\n"
            )
            hostname = path / "hostname"
            hostname.write_text("#!/bin/sh\nprintf '%s\\n' \"$FAKE_HOST\"\n")
            for executable in (ssh, systemctl, hostname):
                executable.chmod(0o755)
            maintenance_file = path / "maintenance"
            lock_file = path / "lock"
            if maintenance:
                maintenance_file.touch()
            env = dict(
                os.environ,
                PATH=f"{path}:{os.environ['PATH']}",
                CALLS=str(calls),
                FAKE_HOST=host,
                FAKE_EXPECTED_HOST="roomhacker-server-100",
                FAKE_UNIT="noticeplace-mesh-api.service",
                FAKE_MAINTENANCE=str(maintenance_file),
                FAKE_LOCK=str(lock_file),
                FAKE_ENABLED=enabled,
                FAKE_STATE=state,
                NOTICEPLACE_RECOVERY_SSH_TARGET="root@192.168.2.100",
                NOTICEPLACE_RECOVERY_EXPECTED_HOST="roomhacker-server-100",
                NOTICEPLACE_RECOVERY_UNIT="noticeplace-mesh-api.service",
                NOTICEPLACE_RECOVERY_MAINTENANCE_FILE=str(maintenance_file),
                NOTICEPLACE_RECOVERY_LOCK_FILE=str(lock_file),
                NOTICEPLACE_RECOVERY_TIMEOUT_SECONDS="5",
            )
            result = subprocess.run(["sh", str(SOURCE)], env=env, capture_output=True, text=True)
            return result.returncode, calls.read_text().splitlines() if calls.exists() else []

    def test_running_never_restarts(self):
        for state in ("active", "activating", "deactivating", "reloading"):
            self.assertEqual(self.run_case(state), (0, []))

    def test_failed_or_inactive_enabled_starts(self):
        for state in ("failed", "inactive"):
            code, calls = self.run_case(state)
            self.assertEqual(code, 0)
            self.assertIn("start --no-block noticeplace-mesh-api.service", calls)

    def test_disabled_and_maintenance_respected(self):
        self.assertEqual(self.run_case("failed", enabled="disabled"), (0, []))
        self.assertEqual(self.run_case("inactive", maintenance=True), (0, []))

    def test_wrong_host_refused(self):
        self.assertEqual(self.run_case("failed", host="wrong")[0], 2)

    def test_unknown_state_refused(self):
        self.assertEqual(self.run_case("unknown")[0], 1)


if __name__ == "__main__":
    unittest.main()
