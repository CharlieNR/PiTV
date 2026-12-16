"""Hardware-free tests for the AirPlay speaker / screen-mirror split."""
from __future__ import annotations

import re
import unittest
from unittest.mock import mock_open, patch

import tv_menu


class HomeShortcutTests(unittest.TestCase):
    def test_music_and_mirror_are_separate_shortcuts(self):
        keys = [key for _label, _cmd, key in tv_menu.ART_OPTIONS]
        self.assertIn("MUSIC", keys)
        self.assertIn("MIRROR", keys)
        self.assertEqual(keys[-1], "GAMES")
        self.assertEqual(len(tv_menu.ART_OPTIONS), len(tv_menu.MODERN_HOME_ITEMS))

    def test_new_destinations_have_icons(self):
        import pitv_artwork
        self.assertEqual(pitv_artwork.ICON_MAP["MUSIC"], "speaker")
        self.assertEqual(pitv_artwork.ICON_MAP["MIRROR"], "screen-share")


class MirrorArgumentTests(unittest.TestCase):
    @staticmethod
    def _value(args, flag):
        return args[args.index(flag) + 1]

    def test_kms_path_uses_hardware_plane_without_modesetting(self):
        args = tv_menu._mirror_uxplay_args("kms", True, (1920, 1080))
        sink = self._value(args, "-vs")
        self.assertTrue(sink.startswith("kmssink"))
        # force-modesetting changes the HDMI mode and makes the TV stretch the
        # picture; a fixed render rectangle breaks rotation. Neither is used.
        self.assertNotIn("force-modesetting", sink)
        self.assertNotIn("render-rectangle", " ".join(args))
        self.assertIn("-v4l2", args)
        self.assertEqual(self._value(args, "-srgb"), "no")
        self.assertEqual(self._value(args, "-n"), tv_menu.AIRPLAY_NAME)

    def test_fbdev_path_pads_instead_of_stretching(self):
        args = tv_menu._mirror_uxplay_args("fbdev", True, (1920, 1080))
        converter = self._value(args, "-vc")
        self.assertIn("videobox autocrop=true", converter)
        self.assertIn("pixel-aspect-ratio=1/1", converter)
        self.assertIn("width=1920,height=1080", converter)
        self.assertEqual(self._value(args, "-vd"), "v4l2h264dec")
        self.assertTrue(self._value(args, "-vs").startswith("fbdevsink"))

    def test_fbdev_software_fallback_never_scales_on_the_cpu_to_full_screen(self):
        args = tv_menu._mirror_uxplay_args("fbdev", False, (1920, 1080))
        self.assertIn("-avdec", args)
        converter = self._value(args, "-vc")
        self.assertNotIn("width=1920", converter)
        self.assertLess(args.index("-avdec"), args.index("-vc"))

    def test_device_id_is_stable_and_locally_administered(self):
        with patch("builtins.open", mock_open(read_data="abc123\n")):
            first = tv_menu._mirror_device_id()
            second = tv_menu._mirror_device_id()
        self.assertEqual(first, second)
        self.assertRegex(first, r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
        first_octet = int(first[:2], 16)
        self.assertEqual(first_octet & 0x03, 0x02)


class OutputSettingTests(unittest.TestCase):
    def test_unknown_values_fall_back_to_auto(self):
        with patch.object(tv_menu.pitv_state, "read_value", return_value="bogus"):
            self.assertEqual(tv_menu._mirror_output_setting(), "auto")
        with patch.object(tv_menu.pitv_state, "read_value", return_value="FBDEV"):
            self.assertEqual(tv_menu._mirror_output_setting(), "fbdev")


class PriorityTests(unittest.TestCase):
    def test_no_prefix_without_permission(self):
        import resource
        with patch.object(resource, "getrlimit", return_value=(0, 0)):
            self.assertEqual(tv_menu._receiver_priority_prefix(), [])

    def test_prefix_when_limitnice_allows_it(self):
        import resource
        with patch.object(resource, "getrlimit", return_value=(30, 30)), \
                patch.object(tv_menu.shutil, "which", return_value="/usr/bin/nice"):
            self.assertEqual(
                tv_menu._receiver_priority_prefix(),
                ["/usr/bin/nice", "-n", str(tv_menu.RECEIVER_NICE)],
            )


class UxPlayLogPatternTests(unittest.TestCase):
    def test_connection_request_pattern_extracts_device_name(self):
        line = "connection request from Charlie's iPhone (iPhone16,1) with deviceID = AA:BB"
        match = re.search(r"connection request from (.*?) \((.*?)\) with deviceID", line)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "Charlie's iPhone")


if __name__ == "__main__":
    unittest.main()
