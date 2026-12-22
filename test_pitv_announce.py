"""Tests for TV announcements that need no TV, display hardware or gamepad."""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pitv_announce
import pitv_framebuffer
import pitv_imposter
import pitv_overlay
import tv_menu


def _wait_for(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _process_state(pid: int) -> str:
    stat_line = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return stat_line.rpartition(")")[2].split()[0]


class MessageTests(unittest.TestCase):
    def test_text_cannot_add_a_second_fifo_command(self):
        text = pitv_announce.clean_text("Dinner\nTV_OFF\r\n\x00now")
        self.assertEqual(text, "Dinner TV_OFF now")
        line = pitv_announce.encode_command("a", "Café “7pm”", 10, "Sam")
        self.assertNotIn("\n", line)
        self.assertTrue(line.isascii())
        self.assertEqual(pitv_announce.decode_command(line)["text"], "Café “7pm”")

    def test_limits(self):
        for bad in ("", "   ", "\U0001F355", "x" * (pitv_announce.MAX_CHARS + 1)):
            with self.subTest(text=bad), self.assertRaises(ValueError):
                pitv_announce.clean_text(bad)
        for bad in ("2", "61", "soon", "1e1"):
            with self.subTest(seconds=bad), self.assertRaises(ValueError):
                pitv_announce.clean_seconds(bad)
        self.assertEqual(pitv_announce.clean_seconds(""), pitv_announce.DEFAULT_SECONDS)

    def test_invalid_fifo_lines_are_rejected(self):
        for line in ("ANNOUNCE ", "ANNOUNCE hello", "ANNOUNCE []",
                     'ANNOUNCE {"text":"x","seconds":9999}'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                pitv_announce.decode_command(line)

    def test_nothing_is_sent_unless_the_tv_is_on(self):
        for state, message in (("off", pitv_announce.TV_OFF_MESSAGE),
                               ("unknown", pitv_announce.TV_UNKNOWN_MESSAGE)):
            with self.subTest(state=state), \
                    patch.object(pitv_announce, "tv_state", return_value=state), \
                    patch.object(pitv_announce, "_write_fifo") as write:
                self.assertEqual(pitv_announce.send("Hi"), (False, message))
                write.assert_not_called()


class FakeHost:
    def __init__(self):
        self.events: list[str] = []
        self.refuse = ""
        self.stop = False
        self.back = False
        self.show_error: Exception | None = None

    def refusal(self):
        return self.refuse

    def begin(self):
        self.events.append("begin")
        return 0.0

    def show(self, text):
        if self.show_error:
            raise self.show_error
        self.events.append(f"show {text}")
        return MagicMock(close=lambda: self.events.append("close"))

    def should_stop(self):
        return self.stop

    def dismissed(self):
        pressed, self.back = self.back, False
        return pressed

    def end(self):
        self.events.append("end")

    def log(self, message):
        pass


class AnnouncerTests(unittest.TestCase):
    def setUp(self):
        self.host = FakeHost()
        self.announcer = pitv_announce.Announcer(self.host)
        self.results: dict[str, tuple[bool, str]] = {}
        for item in (
            patch.object(pitv_announce, "mark_active"),
            patch.object(pitv_announce, "publish_result",
                         side_effect=lambda i, ok, m: self.results.__setitem__(i, (ok, m))),
        ):
            item.start()
            self.addCleanup(item.stop)

    def _item(self, ident="a", seconds=30):
        return {"id": ident, "text": ident, "seconds": seconds, "from": "test"}

    def _finished(self):
        return _wait_for(lambda: not self.announcer.active)

    def test_it_pauses_shows_and_resumes_and_blocks_loops_meanwhile(self):
        self.assertTrue(self.announcer.request(self._item(seconds=0.4)))
        self.assertTrue(self.announcer.active)
        self.assertGreater(self.announcer.wait_until_clear(), 0.2)
        self.assertEqual(self.host.events, ["begin", "show a", "close", "end"])
        self.assertTrue(self.results["a"][0])
        self.assertEqual(self.announcer.wait_until_clear(), 0.0)

    def test_refusal_touches_nothing(self):
        self.host.refuse = "The TV is off"
        self.assertFalse(self.announcer.request(self._item()))
        self.assertEqual(self.host.events, [])
        self.assertEqual(self.results["a"], (False, "The TV is off"))

    def test_tv_going_off_ends_it_and_still_resumes(self):
        self.announcer.request(self._item())
        self.assertTrue(_wait_for(lambda: "a" in self.results))
        self.host.stop = True
        self.assertTrue(self._finished())
        self.assertEqual(self.host.events[-2:], ["close", "end"])

    def test_mashed_buttons_do_not_dismiss_it_at_once(self):
        with patch.object(pitv_announce, "DISMISS_GRACE", 0.5):
            self.announcer.request(self._item())
            self.assertTrue(_wait_for(lambda: "a" in self.results))
            self.host.back = True
            time.sleep(0.3)
            self.assertTrue(self.announcer.active)
            time.sleep(0.4)
            self.host.back = True
            self.assertTrue(self._finished())

    def test_a_newer_announcement_replaces_the_current_one_without_resuming(self):
        self.announcer.request(self._item("a"))
        self.assertTrue(_wait_for(lambda: "a" in self.results))
        self.announcer.request(self._item("b", seconds=0.2))
        self.assertTrue(self._finished())
        self.assertEqual(self.host.events,
                         ["begin", "show a", "close", "show b", "close", "end"])

    def test_a_drawing_failure_is_reported_and_the_game_resumes(self):
        self.host.show_error = RuntimeError("no plane")
        self.announcer.request(self._item())
        self.assertTrue(self._finished())
        self.assertFalse(self.results["a"][0])
        self.assertEqual(self.host.events, ["begin", "end"])

    def test_a_failure_while_pausing_cannot_leave_it_stuck(self):
        with patch.object(self.host, "begin", side_effect=OSError("boom")):
            self.announcer.request(self._item())
            self.assertTrue(self._finished())
        self.assertFalse(self.results["a"][0])


@unittest.skipUnless(sys.platform == "linux", "uses Linux process control")
class PauseTests(unittest.TestCase):
    def test_a_game_and_its_children_are_frozen_and_continued(self):
        # Like NetHack: a wrapper script that runs the real game as a child.
        wrapper = subprocess.Popen(["sh", "-c", "sleep 60; true"])
        self.addCleanup(wrapper.wait)
        self.addCleanup(wrapper.kill)
        self.assertTrue(_wait_for(lambda: len(pitv_announce.process_tree(wrapper.pid)) == 2))
        child = pitv_announce.process_tree(wrapper.pid)[1]
        self.addCleanup(os.kill, child, 9)
        stopped = pitv_announce.pause_processes(wrapper.pid)
        self.assertEqual(stopped, [wrapper.pid, child])
        for pid in stopped:
            self.assertTrue(_wait_for(lambda: _process_state(pid) == "T"))
        self.assertIsNone(wrapper.poll())
        pitv_announce.resume_processes(stopped)
        for pid in stopped:
            self.assertTrue(_wait_for(lambda: _process_state(pid) == "S"))


class MenuHostTests(unittest.TestCase):
    def setUp(self):
        self.host = tv_menu._AnnouncementHost()
        for name, value in (("tv_power_state", "on"), ("hard_locked", False),
                            ("force_home_requested", False), ("fake_off_active", False),
                            ("tv_input_phys", None)):
            item = patch.object(tv_menu, name, value)
            item.start()
            self.addCleanup(item.stop)
        self.commands: list[str] = []
        item = patch.object(tv_menu, "_run_cec_cmd", side_effect=self.commands.append)
        item.start()
        self.addCleanup(item.stop)
        tv_menu.input_queue.clear()
        self.addCleanup(tv_menu.input_queue.clear)

    def test_refuses_unless_the_tv_is_on(self):
        self.assertEqual(self.host.refusal(), "")
        for state in ("off", "unknown"):
            with patch.object(tv_menu, "tv_power_state", state):
                self.assertTrue(self.host.refusal())
        with patch.object(tv_menu, "hard_locked", True):
            self.assertTrue(self.host.refusal())

    def test_another_input_is_borrowed_and_given_back(self):
        with patch.object(tv_menu, "tv_input_phys", tv_menu.SKY_INPUT_PHYS):
            self.assertGreater(self.host.begin(), 0)
            self.host.end()
        self.assertEqual(self.commands, ["tx 1f:82:20:00", "tx 1f:82:10:00"])

    def test_an_input_changed_by_someone_else_is_left_alone(self):
        with patch.object(tv_menu, "tv_input_phys", tv_menu.SKY_INPUT_PHYS):
            self.host.begin()
        with patch.object(tv_menu, "tv_input_phys", "30:00"):
            self.host.end()
        self.assertEqual(self.commands, ["tx 1f:82:20:00"])

    def test_keys_are_swallowed_but_other_requests_are_kept(self):
        request = ("DIRECT_RUN", "CLOCK", None, "")
        tv_menu.input_queue.extend(["UP", request, "LEFT"])
        self.assertFalse(self.host.dismissed())
        self.assertEqual(tv_menu.input_queue, [request])
        tv_menu.input_queue.append("BACK")
        self.assertTrue(self.host.dismissed())
        self.assertEqual(tv_menu.input_queue, [request])

    def test_the_tv_going_off_still_ends_the_game(self):
        self.host.begin()
        with patch.object(tv_menu, "tv_power_state", "off"):
            tv_menu.input_queue[:] = ["HOME"]
            self.assertFalse(self.host.dismissed())
            self.host.end()
        self.assertEqual(tv_menu.input_queue, ["HOME"])

    def test_a_running_game_is_frozen_then_continued(self):
        game = subprocess.Popen(["sleep", "60"])
        self.addCleanup(game.wait)
        self.addCleanup(game.kill)
        self.addCleanup(tv_menu._set_foreground_process, None)
        tv_menu._set_foreground_process(game)
        self.host.begin()
        self.assertTrue(_wait_for(lambda: _process_state(game.pid) == "T"))
        self.host.end()
        self.assertTrue(_wait_for(lambda: _process_state(game.pid) == "S"))

    def test_screen_mirroring_is_not_frozen(self):
        receiver = subprocess.Popen(["sleep", "60"])
        self.addCleanup(receiver.wait)
        self.addCleanup(receiver.kill)
        self.addCleanup(tv_menu._set_foreground_process, None)
        tv_menu._set_foreground_process(receiver, pausable=False)
        self.host.begin()
        time.sleep(0.1)
        self.assertNotEqual(_process_state(receiver.pid), "T")
        self.host.end()

    def test_a_remote_key_never_reaches_the_game_underneath(self):
        announcer = MagicMock(active=True)
        with patch.object(tv_menu, "_announcer", announcer), \
                patch.object(tv_menu, "controller_mode", "GAME_EXTERNAL"), \
                patch.object(tv_menu, "_ensure_remote_ui") as keyboard:
            tv_menu.route_remote_key("LEFT")
            announcer.dismiss.assert_not_called()
            tv_menu.route_remote_key("BACK")
            announcer.dismiss.assert_called_once()
            tv_menu._press_keys([1])
            keyboard.assert_not_called()
        self.assertEqual(tv_menu.input_queue, [])


class ImposterPauseTests(unittest.TestCase):
    def test_the_vote_timer_stops_while_paused(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(pitv_imposter, "STATE_PATH", f"{folder}/state"), \
                patch.object(pitv_imposter, "LOCK_PATH", f"{folder}/lock"):
            pitv_imposter.create_game("g", ["A", "B", "C"], "")
            now = time.time()
            with pitv_imposter._transaction(True) as state:
                state["phase"] = "vote"
                state["vote_ends_at"] = now + 5
            with patch.object(pitv_imposter.time, "time", return_value=now):
                pitv_imposter.pause_deadlines()
            later = now + 30
            with patch.object(pitv_imposter.time, "time", return_value=later):
                pitv_imposter.advance_deadlines("g")
                self.assertEqual(pitv_imposter.read_state()["phase"], "vote")
                pitv_imposter.resume_deadlines()
                state = pitv_imposter.read_state()
            self.assertAlmostEqual(state["vote_ends_at"], later + 5, places=3)
            self.assertNotIn("paused_at", state)


class PlaneTests(unittest.TestCase):
    RGB565 = pitv_overlay._FORMAT_RGB565

    def _plane(self, ident, zpos, crtc=0, fb=0, possible=1, overlay=True, formats=None):
        return {"id": ident, "crtc": crtc, "fb": fb, "possible": possible,
                "zpos": zpos, "overlay": overlay,
                "formats": {self.RGB565} if formats is None else formats}

    def test_uses_the_top_idle_overlay_above_the_video(self):
        planes = [self._plane(1, 0, crtc=9, fb=5, overlay=False),
                  self._plane(2, 1, crtc=9, fb=6),
                  self._plane(3, 2), self._plane(4, 3),
                  self._plane(5, 7, possible=2), self._plane(6, 8, formats={1}),
                  self._plane(7, 9, overlay=False)]
        self.assertEqual(pitv_overlay.choose_plane(planes, 9, 0), 4)

    def test_refuses_rather_than_drawing_underneath(self):
        with self.assertRaises(pitv_overlay.OverlayError):
            pitv_overlay.choose_plane(
                [self._plane(2, 9, crtc=9, fb=6), self._plane(3, 2)], 9, 0)
        with self.assertRaises(pitv_overlay.OverlayError):
            pitv_overlay.choose_plane([self._plane(2, 1, crtc=9, fb=6)], 9, 0)

    def test_struct_sizes_match_the_kernel(self):
        # The size is encoded in bits 16-29 of each request number.
        for request, struct in (
            (pitv_overlay._GETRESOURCES, pitv_overlay._CardRes),
            (pitv_overlay._GETCRTC, pitv_overlay._Crtc),
            (pitv_overlay._GETPLANERESOURCES, pitv_overlay._PlaneRes),
            (pitv_overlay._GETPLANE, pitv_overlay._GetPlane),
            (pitv_overlay._SETPLANE, pitv_overlay._SetPlane),
            (pitv_overlay._CREATE_DUMB, pitv_overlay._CreateDumb),
            (pitv_overlay._MAP_DUMB, pitv_overlay._MapDumb),
            (pitv_overlay._DESTROY_DUMB, pitv_overlay._DestroyDumb),
            (pitv_overlay._ADDFB2, pitv_overlay._FbCmd2),
            (pitv_overlay._OBJ_GETPROPERTIES, pitv_overlay._ObjProperties),
            (pitv_overlay._GETPROPERTY, pitv_overlay._Property),
        ):
            with self.subTest(struct=struct.__name__):
                self.assertEqual((request >> 16) & 0x3FFF, ctypes.sizeof(struct))


class FakeCard:
    """Just enough of a KMS driver: one 1080p screen, a primary and overlays."""

    def __init__(self, pixels_path: str):
        self.path = pixels_path
        self.planes = {31: [0, 0, 0, 1], 32: [1, 0, 0, 0], 33: [2, 0, 0, 0]}
        self.planes[31][1:3] = [50, 7]          # the game's own picture
        self.calls: list[str] = []
        self.fail_setplane = False

    @staticmethod
    def _fill(pointer, kind, values):
        if pointer:
            (kind * len(values)).from_address(pointer)[:] = values

    def ioctl(self, fd, request, arg=0):
        o = pitv_overlay
        if request == o._GETRESOURCES:
            if arg.count_crtcs:
                self._fill(arg.crtc_id_ptr, ctypes.c_uint32, [50])
            arg.count_crtcs, arg.count_connectors = 1, 2
        elif request == o._GETCRTC:
            arg.mode_valid, arg.mode.hdisplay, arg.mode.vdisplay = 1, 1920, 1080
        elif request == o._GETPLANERESOURCES:
            if arg.count_planes:
                self._fill(arg.plane_id_ptr, ctypes.c_uint32, list(self.planes))
            arg.count_planes = len(self.planes)
        elif request == o._GETPLANE:
            _zpos, arg.crtc_id, arg.fb_id, _type = self.planes[arg.plane_id]
            arg.possible_crtcs = 1
            if arg.count_format_types:
                self._fill(arg.format_type_ptr, ctypes.c_uint32, [1, o._FORMAT_RGB565])
            arg.count_format_types = 2
        elif request == o._OBJ_GETPROPERTIES:
            zpos, _crtc, _fb, kind = self.planes[arg.obj_id]
            if arg.count_props:
                self._fill(arg.props_ptr, ctypes.c_uint32, [1, 2])
                self._fill(arg.prop_values_ptr, ctypes.c_uint64, [kind, zpos])
            arg.count_props = 2
        elif request == o._GETPROPERTY:
            arg.name = {1: b"type", 2: b"zpos"}[arg.prop_id]
        elif request == o._CREATE_DUMB:
            # A pitch wider than the row, as real hardware may need.
            arg.handle, arg.pitch = 9, arg.width * 2 + 64
            arg.size = arg.pitch * arg.height
            os.truncate(self.path, arg.size)
            self.pitch = arg.pitch
        elif request == o._MAP_DUMB:
            arg.offset = 0
        elif request == o._ADDFB2:
            arg.fb_id = 77
        elif request == o._SETPLANE:
            if self.fail_setplane:
                raise PermissionError(13, "Permission denied")
            self.planes[arg.plane_id][1:3] = [arg.crtc_id, arg.fb_id]
            self.calls.append(f"plane {arg.plane_id} fb {arg.fb_id} "
                              f"{arg.crtc_w}x{arg.crtc_h} from "
                              f"{arg.src_w >> 16}x{arg.src_h >> 16}")
        elif request == o._RMFB:
            self.calls.append("rmfb")
        elif request == o._DESTROY_DUMB:
            self.calls.append("destroy")
        elif request == o._DROP_MASTER:
            self.calls.append("drop")
        else:
            raise AssertionError(hex(request))
        return 0


class OverlayTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dri = Path(folder.name)
        (self.dri / "card0").touch()
        self.card = FakeCard(str(self.dri / "card0"))
        for item in (patch.object(pitv_overlay.fcntl, "ioctl", self.card.ioctl),
                     patch.object(pitv_overlay, "DRI_DIR", folder.name)):
            item.start()
            self.addCleanup(item.stop)
        self.image = pitv_overlay.render_announcement("Dinner is ready")

    def test_shows_above_the_game_and_cleans_up(self):
        overlay = pitv_overlay.show(self.image)
        self.assertEqual(self.card.calls, ["plane 33 fb 77 1920x1080 from 1280x720"])
        data = (self.dri / "card0").read_bytes()
        expected = bytes(pitv_framebuffer.pack_rgb565(self.image))
        for y in (0, 100, 719):
            start = y * self.card.pitch
            self.assertEqual(data[start:start + 2560], expected[y * 2560:(y + 1) * 2560])
        overlay.close()
        overlay.close()
        self.assertEqual(self.card.calls[1:], ["plane 33 fb 0 0x0 from 0x0", "rmfb", "destroy"])
        self.assertEqual(self.card.planes[31][1:3], [50, 7])   # untouched

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "pidfd_open"), "Linux only")
    def test_borrows_the_display_from_the_game(self):
        # A real child process holding the card open, and the real system calls.
        with open(self.dri / "card0", "r+b") as card:
            game = subprocess.Popen(["sleep", "60"], stdin=card)
        self.addCleanup(game.wait)
        self.addCleanup(game.kill)
        with patch.object(pitv_overlay.os, "open", side_effect=AssertionError("opened itself")):
            overlay = pitv_overlay.show(self.image, [game.pid])
        self.assertEqual(self.card.planes[33][1:3], [50, 77])
        overlay.close()

    def test_a_game_that_cannot_be_covered_is_an_error_not_a_hidden_message(self):
        self.card.fail_setplane = True
        with patch.object(pitv_overlay, "_card_descriptors", return_value=[5]), \
                patch.object(pitv_overlay, "borrow_descriptor",
                             side_effect=lambda pid, fd: os.open(self.dri / "card0", os.O_RDWR)), \
                patch.object(pitv_overlay, "_FramebufferOverlay") as framebuffer:
            with self.assertRaises(pitv_overlay.OverlayError):
                pitv_overlay.show(self.image, [1])
            framebuffer.assert_not_called()

    def test_mirroring_can_take_the_display_while_it_is_up(self):
        pitv_overlay.show(self.image, share=True).close()
        self.assertIn("drop", self.card.calls)

    def test_framebuffer_fallback_puts_the_screen_back(self):
        self.card.fail_setplane = True
        with patch.object(pitv_framebuffer, "save_screen", return_value="old"), \
                patch.object(pitv_framebuffer, "prepare_image"), \
                patch.object(pitv_framebuffer, "display_prepared_frame"), \
                patch.object(pitv_framebuffer, "restore_screen") as restore:
            overlay = pitv_overlay.show(self.image)
            busy = []
            other = threading.Thread(target=lambda: busy.append(
                not pitv_framebuffer.DISPLAY_LOCK.acquire(blocking=False)))
            other.start()
            other.join()
            self.assertEqual(busy, [True])       # the menu can't draw over it
            overlay.close()
            restore.assert_called_once_with("old")

    def test_the_longest_message_fits(self):
        for text in ("W" * pitv_announce.MAX_CHARS, "wide words " * 10 + "end"):
            image = pitv_overlay.render_announcement(text)
            self.assertEqual(image.size, pitv_overlay.SIZE)


class SetgidGameTests(unittest.TestCase):
    def test_only_a_setgid_game_in_our_own_groups_is_changed(self):
        if not shutil.which("setpriv"):
            self.skipTest("setpriv is not installed")
        with tempfile.TemporaryDirectory() as folder:
            game = os.path.join(folder, "game")
            Path(game).touch()
            self.assertEqual(tv_menu._without_setgid([game]), [game])
            os.chmod(game, 0o2755)
            group = os.stat(game).st_gid
            with patch.object(tv_menu.os, "getgroups", return_value=[group]):
                self.assertEqual(tv_menu._without_setgid([game])[1:], ["--no-new-privs", game])
            with patch.object(tv_menu.os, "getgroups", return_value=[]):
                self.assertEqual(tv_menu._without_setgid([game]), [game])


if __name__ == "__main__":
    unittest.main()
