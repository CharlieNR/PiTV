#!/usr/bin/env python3
"""TV announcements: a full-screen message over whatever PiTV is showing.

Sending (the admin web page and `screen announce`) and showing (tv_menu.py)
share this module so both sides agree on the limits and the message format:

  sender  -> FIFO    ANNOUNCE {"id": ..., "text": ..., "seconds": ..., "from": ...}
  tv_menu -> RESULT_FILE   what happened to that id, so the sender is told

An announcement is refused unless the TV is known to be on. Both sides check:
the sender so it can answer at once, tv_menu because it knows for certain.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import sys
import tempfile
import threading
import time
import unicodedata

FIFO = "/tmp/tv_menu.fifo"
TV_STATE_FILE = "/tmp/pitv-tv-state"
RESULT_FILE = "/tmp/pitv-announcement.json"
# Holds the time the announcement ends. controller-to-keys.py ignores the
# gamepad until then, so presses are not saved up for the paused game.
ACTIVE_FILE = "/tmp/pitv-announcement-active"

MAX_CHARS = 120
MIN_SECONDS, DEFAULT_SECONDS, MAX_SECONDS = 3, 10, 60
REPLY_TIMEOUT = 8.0
# A button mashed in a game must not dismiss the message before it is read.
DISMISS_GRACE = 1.5

TV_OFF_MESSAGE = "The TV is off, so nothing was shown."
TV_UNKNOWN_MESSAGE = "PiTV can't tell whether the TV is on, so nothing was shown."


# ── the message ──────────────────────────────────────────────────────
def clean_text(text: object) -> str:
    """One line of displayable text, or ValueError saying what is wrong."""
    # Emoji and invisible characters are dropped: the TV font has no glyphs for
    # them. Control characters would also let text add lines to the FIFO.
    kept = "".join(
        " " if ch.isspace() else ch for ch in str(text)
        if ch.isspace() or (ord(ch) <= 0xFFFF
                            and unicodedata.category(ch)[0] != "C"
                            and not 0xFE00 <= ord(ch) <= 0xFE0F))
    cleaned = " ".join(kept.split())
    if not cleaned:
        raise ValueError("Type a message first (emoji can't be shown on the TV).")
    if len(cleaned) > MAX_CHARS:
        raise ValueError(f"Keep the message to {MAX_CHARS} characters or fewer.")
    return cleaned


def clean_seconds(value: object) -> int:
    try:
        seconds = int(str(value).strip() or DEFAULT_SECONDS)
    except ValueError:
        raise ValueError("The time must be a whole number of seconds.") from None
    if not MIN_SECONDS <= seconds <= MAX_SECONDS:
        raise ValueError(f"Choose between {MIN_SECONDS} and {MAX_SECONDS} seconds.")
    return seconds


def encode_command(ident: str, text: str, seconds: int, sender: str) -> str:
    # ASCII JSON: one line whatever the text holds, in any locale.
    return "ANNOUNCE " + json.dumps(
        {"id": ident, "text": text, "seconds": seconds, "from": sender},
        ensure_ascii=True, separators=(",", ":"))


def decode_command(line: str) -> dict:
    """Parse and re-check a FIFO line. Raises ValueError if it is not valid."""
    try:
        data = json.loads(line.split(" ", 1)[1])
    except (IndexError, ValueError) as exc:
        raise ValueError("malformed announcement") from exc
    if not isinstance(data, dict):
        raise ValueError("malformed announcement")
    return {
        "id": str(data.get("id", ""))[:40],
        "text": clean_text(data.get("text", "")),
        "seconds": clean_seconds(data.get("seconds", DEFAULT_SECONDS)),
        "from": " ".join(str(data.get("from", "")).split())[:40] or "unknown",
    }


def _write_private(path: str, text: str) -> None:
    """Replace a /tmp file atomically, never following a planted link."""
    fd, temporary = tempfile.mkstemp(prefix=".pitv-announce-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except OSError:
        os.unlink(temporary)
        raise


def publish_result(ident: str, shown: bool, message: str) -> None:
    try:
        _write_private(RESULT_FILE, json.dumps(
            {"id": ident, "shown": shown, "message": message}))
    except OSError:
        pass


def mark_active(ends_at: float | None) -> None:
    try:
        if ends_at is None:
            os.remove(ACTIVE_FILE)
        else:
            _write_private(ACTIVE_FILE, f"{ends_at:.1f}")
    except OSError:
        pass


# ── sending ──────────────────────────────────────────────────────────
def tv_state() -> str:
    try:
        with open(TV_STATE_FILE, encoding="ascii") as handle:
            return handle.read().strip().lower()
    except (OSError, ValueError):
        return "unknown"


def _write_fifo(line: str) -> bool:
    try:
        fd = os.open(FIFO, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        os.write(fd, (line + "\n").encode("ascii"))
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _read_result(ident: str) -> dict | None:
    try:
        with open(RESULT_FILE, encoding="ascii") as handle:
            result = json.load(handle)
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) and result.get("id") == ident else None


def send(text: object, seconds: object = DEFAULT_SECONDS,
         sender: str = "unknown") -> tuple[bool, str]:
    """Show an announcement. Returns (shown, message for the person who sent it)."""
    try:
        text, seconds = clean_text(text), clean_seconds(seconds)
    except ValueError as exc:
        return False, str(exc)
    state = tv_state()
    if state != "on":
        return False, TV_OFF_MESSAGE if state == "off" else TV_UNKNOWN_MESSAGE
    ident = secrets.token_hex(8)
    if not _write_fifo(encode_command(ident, text, seconds, sender)):
        return False, "The PiTV menu isn't running, so nothing was shown."
    deadline = time.monotonic() + REPLY_TIMEOUT
    while time.monotonic() < deadline:
        result = _read_result(ident)
        if result is not None:
            return bool(result.get("shown")), str(result.get("message", ""))
        time.sleep(0.1)
    return False, "PiTV didn't confirm the announcement. Check the TV or `screen log`."


def dismiss() -> bool:
    return _write_fifo("ANNOUNCE_CLEAR")


# ── pausing a program ────────────────────────────────────────────────
def process_tree(pid: int) -> list[int]:
    """The process and all its descendants; some games start from a wrapper."""
    children: dict[int, list[int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as handle:
                # The name field may hold spaces and brackets: split after it.
                parent = int(handle.read().rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(name))
    tree = [pid]
    for current in tree:
        tree.extend(children.get(current, ()))
    return tree


def pause_processes(pid: int) -> list[int]:
    """Freeze a program and its children. Returns the ids to resume."""
    stopped: list[int] = []
    while True:
        # Look again after stopping: a child may have appeared meanwhile.
        fresh = [item for item in process_tree(pid) if item not in stopped]
        if not fresh:
            return stopped
        for item in fresh:
            try:
                os.kill(item, signal.SIGSTOP)
            except OSError:
                pass
            stopped.append(item)


def resume_processes(pids: list[int]) -> None:
    for item in reversed(pids):
        try:
            os.kill(item, signal.SIGCONT)
        except OSError:
            pass


# ── showing ──────────────────────────────────────────────────────────
class Announcer:
    """Runs announcements one after another in a background thread.

    `host` is what the announcer needs from tv_menu:
      refusal() -> str      why nothing may be shown now, or ""
      begin() -> float      pause what is running; extra seconds to allow
      show(text) -> object  put the picture up; the result has close()
      should_stop() -> bool the TV went off, or PiTV was told to go home
      dismissed() -> bool   someone pressed Back since the last call
      end()                 resume everything
      log(message)
    """

    def __init__(self, host):
        self.host = host
        self._lock = threading.Lock()
        self._pending: dict | None = None
        self._running = False
        self._idle = threading.Event()
        self._idle.set()
        self._dismiss = threading.Event()
        self._shown_at = 0.0

    @property
    def active(self) -> bool:
        return not self._idle.is_set()

    def wait_until_clear(self) -> float:
        """Block the calling loop while a message is up; returns the seconds lost."""
        if self._idle.is_set():
            return 0.0
        started = time.monotonic()
        self._idle.wait()
        return time.monotonic() - started

    def request(self, item: dict) -> bool:
        reason = self.host.refusal()
        if reason:
            self.host.log(f"Announcement from {item['from']} refused: {reason}")
            publish_result(item["id"], False, reason)
            return False
        with self._lock:
            replaced, self._pending = self._pending, item
            if not self._running:
                self._running = True
                self._idle.clear()
                threading.Thread(target=self._run, name="pitv-announce", daemon=True).start()
        if replaced:
            publish_result(replaced["id"], False, "A newer announcement replaced this one.")
        return True

    def dismiss(self) -> None:
        """Take the message down, unless it has only just appeared."""
        if self._shown_at and time.monotonic() - self._shown_at >= DISMISS_GRACE:
            self._dismiss.set()

    def _take_pending(self) -> dict | None:
        with self._lock:
            item, self._pending = self._pending, None
            return item

    def _run(self) -> None:
        while True:
            try:
                extra = self.host.begin()
                while (item := self._take_pending()) is not None:
                    self._show(item, extra)
                    extra = 0.0
            except Exception as exc:
                self.host.log(f"Announcement error: {type(exc).__name__}: {exc}")
                failed = self._take_pending()
                if failed is not None:
                    publish_result(failed["id"], False,
                                   "PiTV couldn't show it. See `screen log`.")
            finally:
                mark_active(None)
                try:
                    self.host.end()
                except Exception as exc:
                    self.host.log(f"Announcement clean-up error: {type(exc).__name__}: {exc}")
            with self._lock:
                # Checked under the lock so a request that arrived during the
                # clean-up is shown rather than lost.
                if self._pending is None:
                    self._running = False
                    self._idle.set()
                    return

    def _show(self, item: dict, extra: float) -> None:
        try:
            picture = self.host.show(item["text"])
        except Exception as exc:
            self.host.log(f"Announcement could not be shown: {type(exc).__name__}: {exc}")
            publish_result(item["id"], False,
                           "PiTV couldn't draw over what's on the TV. See `screen log`.")
            return
        try:
            duration = item["seconds"] + extra
            self._dismiss.clear()
            self._shown_at = time.monotonic()
            mark_active(time.time() + duration + 1)
            # Never log the text: announcements can be personal.
            self.host.log(f"Announcement from {item['from']} shown for "
                          f"{item['seconds']}s ({len(item['text'])} characters)")
            publish_result(item["id"], True, "Showing on the TV now.")
            while time.monotonic() - self._shown_at < duration:
                if self.host.should_stop() or self._pending is not None:
                    break
                if self.host.dismissed():
                    self.dismiss()
                if self._dismiss.is_set():
                    self.host.log("Announcement dismissed")
                    break
                time.sleep(0.1)
        finally:
            self._shown_at = 0.0
            picture.close()


def main(args: list[str]) -> int:
    usage = ("Usage: screen announce \"<message>\" [seconds]\n"
             "       screen announce clear")
    if len(args) == 1 and args[0].lower() == "clear":
        if not dismiss():
            print("The PiTV menu isn't running.", file=sys.stderr)
            return 1
        print("Announcement cleared.")
        return 0
    if not 1 <= len(args) <= 2:
        print(usage, file=sys.stderr)
        return 2
    shown, message = send(args[0], args[1] if len(args) == 2 else DEFAULT_SECONDS,
                          "the command line")
    print(message, file=sys.stdout if shown else sys.stderr)
    return 0 if shown else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
