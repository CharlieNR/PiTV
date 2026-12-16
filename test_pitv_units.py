"""Static checks on PiTV's systemd unit templates."""
from __future__ import annotations

import configparser
import unittest
from pathlib import Path

UNITS = sorted(Path(__file__).resolve().parent.glob("*.service"))


def _load(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    return parser


def _words(parser, section: str, key: str) -> set[str]:
    if not parser.has_option(section, key):
        return set()
    return set(parser.get(section, key).split())


class UnitOrderingTests(unittest.TestCase):
    def test_units_exist(self):
        self.assertTrue(UNITS)

    def test_no_unit_orders_itself_after_its_install_target(self):
        # A target is automatically ordered After= every unit it Wants/Requires.
        # A unit installed into a target and also ordered After= it therefore
        # forms a cycle, and systemd drops jobs at boot to break it.
        for path in UNITS:
            with self.subTest(unit=path.name):
                parser = _load(path)
                install_targets = (_words(parser, "Install", "WantedBy")
                                   | _words(parser, "Install", "RequiredBy"))
                after = _words(parser, "Unit", "After")
                self.assertFalse(install_targets & after,
                                 f"{path.name} is After= its own install target")

    def test_menu_waits_for_boot_to_go_idle(self):
        parser = _load(Path(__file__).resolve().parent / "pitv-menu.service")
        self.assertEqual(parser.get("Service", "Type"), "idle")
        self.assertIn("getty@tty1.service", _words(parser, "Unit", "Conflicts"))


if __name__ == "__main__":
    unittest.main()
