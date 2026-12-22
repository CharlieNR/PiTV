"""Checks that PiTV's Homebridge UI pin, build workflow and installer agree."""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class HomebridgeUiPinTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = json.loads((ROOT / "homebridge-ui.json").read_text())

    def test_source_is_a_known_ui(self) -> None:
        self.assertIn(self.manifest["source"], ("official", "fork"))

    def test_pin_is_a_full_commit_of_the_fork(self) -> None:
        self.assertEqual(self.manifest["repository"], "CharlieNR/homebridge-config-ui-x")
        self.assertRegex(self.manifest["commit"], r"^[0-9a-f]{40}$")

    def test_asset_and_release_names_are_safe(self) -> None:
        self.assertRegex(self.manifest["asset"], r"^[A-Za-z0-9_.-]+\.tgz$")
        self.assertRegex(self.manifest["release_repository"], r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

    def test_workflow_and_installer_use_the_same_release_tag(self) -> None:
        workflow = (ROOT / ".github/workflows/homebridge-ui.yml").read_text()
        installer = (ROOT / "homebridge-ui.sh").read_text()
        self.assertIn("homebridge-ui-", workflow)
        self.assertIn('RELEASE_TAG="homebridge-ui-${PIN_COMMIT:0:12}"', installer)
        self.assertIn("pitvBuild.commit", workflow)
        self.assertIn("pitvBuild.commit", installer)

    def test_installer_verifies_before_installing(self) -> None:
        installer = (ROOT / "homebridge-ui.sh").read_text()
        verify = installer.index("sha256sum --quiet -c")
        install = installer.index("run_npm install -g --omit=dev $allow \"$work/$ASSET\"")
        self.assertLess(verify, install)
        self.assertIn("set_update_policy none", installer)

    def test_deploy_ships_and_runs_the_installer(self) -> None:
        deploy = (ROOT / "deploy.sh").read_text()
        self.assertTrue(re.search(r"cp -f [^\n]*homebridge-ui\.json /opt/pitv/", deploy))
        self.assertIn("homebridge-ui.sh install --no-restart", deploy)

    def test_private_umask_never_reaches_deployed_files(self) -> None:
        deploy = (ROOT / "deploy.sh").read_text()
        self.assertLess(deploy.index("umask 022"), deploy.index("sudo cp -f"))
        self.assertIn('sudo chmod 644 "/opt/pitv/$data_file"', deploy)
        update = (ROOT / "update.sh").read_text()
        self.assertLess(update.index("umask 077"), update.index('umask "$ORIGINAL_UMASK"'))
        self.assertLess(update.index('umask "$ORIGINAL_UMASK"'), update.index("fetch origin"))

    def test_deploy_installs_homebridge_only_when_missing(self) -> None:
        deploy = (ROOT / "deploy.sh").read_text()
        self.assertIn("if homebridge_present; then", deploy)
        self.assertLess(deploy.index("if install_homebridge; then"),
                        deploy.index("homebridge-ui.sh install --no-restart"))

    def test_every_updater_accepts_the_homebridge_branch(self) -> None:
        self.assertIn("experimental|main|HOMEBRIDGE)", (ROOT / "update.sh").read_text())
        self.assertIn("pitv-maintenance update HOMEBRIDGE", (ROOT / "deploy.sh").read_text())
        self.assertIn('"HOMEBRIDGE"}', (ROOT / "pitv-maintenance.py").read_text())


if __name__ == "__main__":
    unittest.main()
