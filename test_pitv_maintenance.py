"""Hardware-free tests for PiTV's maintenance helper."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HELPER_PATH = Path(__file__).with_name("pitv-maintenance.py")
SPEC = importlib.util.spec_from_file_location("pitv_maintenance", HELPER_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("Could not load pitv-maintenance.py for tests.")
pitv_maintenance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pitv_maintenance)


class CompleteShutdownTests(unittest.TestCase):
    def test_shutdown_request_uses_a_detached_fixed_worker(self):
        with patch.object(pitv_maintenance, "_read_config", return_value={}), \
             patch.object(pitv_maintenance, "_write_status") as write_status, \
             patch.object(pitv_maintenance, "_append_log"), \
             patch.object(pitv_maintenance, "_systemd_run") as systemd_run:
            pitv_maintenance._start_system_action("complete-shutdown")

        write_status.assert_called_once()
        args = systemd_run.call_args.args
        kwargs = systemd_run.call_args.kwargs
        self.assertTrue(args[0].startswith("pitv-maint-complete-shutdown-"))
        self.assertEqual(args[1], [
            str(pitv_maintenance.HELPER_PATH), "complete-shutdown-worker"
        ])
        self.assertTrue(kwargs.get("nonblocking"))

    def test_worker_sends_tv_standby_then_waits_then_powers_off(self):
        events = []

        def fake_run(command, **kwargs):
            events.append(("run", command))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_sleep(seconds):
            events.append(("sleep", seconds))

        with patch.object(pitv_maintenance, "_read_config", return_value={}), \
             patch.object(
                 pitv_maintenance,
                 "CEC_COMMAND_SCRIPT",
                 Path(__file__).with_name("cec-cmd.sh"),
             ), \
             patch.object(pitv_maintenance, "_write_status"), \
             patch.object(pitv_maintenance, "_append_log"), \
             patch.object(pitv_maintenance.subprocess, "run", side_effect=fake_run), \
             patch.object(pitv_maintenance.time, "sleep", side_effect=fake_sleep):
            self.assertEqual(pitv_maintenance._complete_shutdown_worker(), 0)

        self.assertEqual(events, [
            ("run", [str(Path(__file__).with_name("cec-cmd.sh")), "standby 0"]),
            ("sleep", 10),
            ("run", ["/usr/bin/systemctl", "poweroff"]),
        ])


class UpToDateDetectionTests(unittest.TestCase):
    def test_clean_requested_branch_at_remote_head_is_up_to_date(self):
        self.assertTrue(pitv_maintenance._is_up_to_date(
            "experimental", "experimental", "abc123", "abc123", ""
        ))

    def test_local_changes_prevent_up_to_date_shortcut(self):
        self.assertFalse(pitv_maintenance._is_up_to_date(
            "experimental", "experimental", "abc123", "abc123", " M tv_menu.py"
        ))

    def test_different_local_and_remote_revisions_need_update(self):
        self.assertFalse(pitv_maintenance._is_up_to_date(
            "experimental", "experimental", "abc123", "def456", ""
        ))

    def test_different_checked_out_branch_needs_switch_and_deploy(self):
        self.assertFalse(pitv_maintenance._is_up_to_date(
            "experimental", "main", "abc123", "abc123", ""
        ))

    def test_unrecognised_branch_is_never_reported_up_to_date(self):
        self.assertFalse(pitv_maintenance._is_up_to_date(
            "other", "other", "abc123", "abc123", ""
        ))


if __name__ == "__main__":
    unittest.main(verbosity=2)
