"""Runs rollback.sh against a pretend Raspberry Pi in a temporary folder."""
from __future__ import annotations

import getpass
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
AS_ROOT = [] if os.geteuid() == 0 else ["sudo", "-n"]

# Stands in for systemd: starting the menu runs the "installed" version, which
# is ready only if its tv_menu.py says GOOD.
SYSTEMCTL = """#!/bin/bash
R="{root}"
case "$1" in
  show) cat "$R/pid" 2>/dev/null || echo 0 ;;
  stop) rm -f "$R/pid" ;;
  restart)
    echo 4242 > "$R/pid"
    if grep -q GOOD "$R/opt/pitv/tv_menu.py"; then echo 4242 > "$R/tmp/pitv-menu-ready"; fi ;;
esac
echo "$@" >> "$R/calls"
"""


def _can_be_root() -> bool:
    return not AS_ROOT or (shutil.which("sudo") is not None and subprocess.run(
        [*AS_ROOT, "true"], capture_output=True, check=False).returncode == 0)


@unittest.skipUnless(_can_be_root(), "needs root in a temporary folder")
class RollbackScriptTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(subprocess.run,
                        [*AS_ROOT, "chown", "-R", str(os.getuid()), folder.name], check=False)
        os.chmod(folder.name, 0o755)
        self.root = Path(folder.name)
        for path in ("bin", "tmp", "opt/pitv", "usr/local/bin", "etc/systemd/system"):
            (self.root / path).mkdir(parents=True)
        stub = self.root / "bin/systemctl"
        stub.write_text(SYSTEMCTL.format(root=self.root), encoding="utf-8")
        stub.chmod(0o755)
        self._install("v1", "GOOD")
        self._systemctl("restart")

    def _install(self, version: str, quality: str) -> None:
        app = self.root / "opt/pitv"
        (app / "tv_menu.py").write_text(f"# {quality} pitv-menu-ready\n", encoding="utf-8")
        (app / "VERSION").write_text(version + "\n", encoding="utf-8")
        shutil.copy(HERE / "pitv_state.py", app)
        (self.root / "usr/local/bin/screen").write_text(version, encoding="utf-8")
        (self.root / "etc/systemd/system/pitv-menu.service").write_text(
            f"[Service]\n# {version}\nUser={getpass.getuser()}\n", encoding="utf-8")

    def _systemctl(self, action: str) -> None:
        subprocess.run([self.root / "bin/systemctl", action], check=True)

    def _update(self, version: str, quality: str) -> None:
        self._install(version, quality)
        for name in ("pid", "tmp/pitv-menu-ready"):
            (self.root / name).unlink(missing_ok=True)
        self._systemctl("restart")

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*AS_ROOT, "env", f"PATH={self.root}/bin:{os.environ['PATH']}",
             f"PITV_ROLLBACK_TEST_ROOT={self.root}",
             f"PITV_STATE_FILE={self.root}/state.json",
             "PITV_ROLLBACK_START_TIMEOUT=4", "PITV_ROLLBACK_STABLE_SECONDS=1",
             "bash", str(HERE / "rollback.sh"), *args],
            capture_output=True, text=True, check=False)

    def _installed(self) -> str:
        return (self.root / "opt/pitv/VERSION").read_text(encoding="utf-8").strip()

    def test_a_good_update_is_kept(self):
        self.assertEqual(self._run("save").returncode, 0)
        self._update("v2", "GOOD")
        result = self._run("check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._installed(), "v2")

    def test_a_menu_that_never_draws_is_undone(self):
        self.assertEqual(self._run("save").returncode, 0)
        self._update("v2", "BROKEN")
        self.assertEqual(self._run("check").returncode, 1)
        result = self._run("restore", "the new menu did not start")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self._installed(), "v1")
        self.assertEqual((self.root / "usr/local/bin/screen").read_text(encoding="utf-8"), "v1")
        self.assertIn("# v1", (self.root / "etc/systemd/system/pitv-menu.service")
                      .read_text(encoding="utf-8"))
        failed = (self.root / "opt/pitv.failed/VERSION").read_text(encoding="utf-8")
        self.assertEqual(failed.strip(), "v2")
        state = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["ROLLBACK_NOTICE"],
                         "PiTV went back to v1: the new menu did not start.")

    def test_a_broken_version_never_replaces_the_saved_one(self):
        self._run("save")
        self._update("v2", "BROKEN")
        self.assertIn("not saved", self._run("save").stdout)
        saved = self.root / "var/lib/pitv/rollback/current/VERSION"
        self.assertEqual(saved.read_text(encoding="utf-8").strip(), "v1")

    def test_restore_without_a_saved_version_changes_nothing(self):
        self.assertEqual(self._run("restore").returncode, 1)
        self.assertEqual(self._installed(), "v1")


class SwitchTests(unittest.TestCase):
    def _status(self, state: str | None) -> int:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            if state is not None:
                path.write_text(state, encoding="utf-8")
            with open(HERE / "pitv_state.py", "rb") as source:
                return subprocess.run(
                    ["python3", "-", "auto-rollback-status"], stdin=source,
                    env={**os.environ, "PITV_STATE_FILE": str(path)}, check=False).returncode

    def test_it_is_off_unless_switched_on(self):
        for state in (None, "{}", "not json", '{"AUTO_ROLLBACK": false}',
                      '{"AUTO_ROLLBACK": "true"}'):
            with self.subTest(state=state):
                self.assertNotEqual(self._status(state), 0)
        self.assertEqual(self._status('{"AUTO_ROLLBACK": true}'), 0)

    def test_deploy_only_uses_it_when_it_is_on(self):
        deploy = (HERE / "deploy.sh").read_text(encoding="utf-8")
        self.assertLess(deploy.index("auto-rollback-status"), deploy.index('" save;'))
        self.assertIn('if [ "$ROLLBACK_ARMED" -eq 1 ]; then', deploy)
        self.assertLess(deploy.index('" save;'), deploy.index("sudo cp -f *.sh"))


if __name__ == "__main__":
    unittest.main()
