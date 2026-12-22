import curses
import fcntl
import html
import hmac
import importlib
import json
import os
import random
import secrets
import re
import selectors
import shutil
import stat
import subprocess
import sys
import termios
import threading
import time
import traceback

import pitv_secrets
import pitv_state
import pitv_imposter
import pitv_framebuffer
import pitv_overlay
import pitv_announce
import pitv_pins

try:
    import pitv_tvui
    GRAPHIC_UI_AVAILABLE = True
    GRAPHIC_UI_IMPORT_ERROR = ""
except Exception as _graphic_ui_import_exc:
    pitv_tvui = None
    GRAPHIC_UI_AVAILABLE = False
    GRAPHIC_UI_IMPORT_ERROR = str(_graphic_ui_import_exc)
_GRAPHIC_UI_FAILED = False
_GRAPHIC_RENDER_RETRY_AFTER = 0.0
_GRAPHIC_IMPORT_RETRY_AFTER = 0.0
_GRAPHIC_LAST_ERROR_LOG = 0.0
_GRAPHIC_WAIT_SCREEN_CLEARED = False


def _ensure_v2_renderer():
    """Retry importing V2 if deployment repairs or installs it while PiTV runs."""
    global GRAPHIC_UI_AVAILABLE, GRAPHIC_UI_IMPORT_ERROR, pitv_tvui
    global _GRAPHIC_IMPORT_RETRY_AFTER
    if GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        return True
    now = time.monotonic()
    if now < _GRAPHIC_IMPORT_RETRY_AFTER:
        return False
    _GRAPHIC_IMPORT_RETRY_AFTER = now + 2.0
    try:
        importlib.invalidate_caches()
        pitv_tvui = importlib.import_module("pitv_tvui")
        GRAPHIC_UI_AVAILABLE = True
        GRAPHIC_UI_IMPORT_ERROR = ""
        return True
    except Exception as exc:
        GRAPHIC_UI_AVAILABLE = False
        GRAPHIC_UI_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
        return False


def _wait_for_v2_renderer():
    """Leave a clean blank framebuffer while V2 is unavailable; never paint curses over it."""
    global _GRAPHIC_WAIT_SCREEN_CLEARED, _GRAPHIC_LAST_ERROR_LOG
    now = time.monotonic()
    if not _GRAPHIC_WAIT_SCREEN_CLEARED:
        try:
            pitv_framebuffer.clear_framebuffer()
        except Exception as exc:
            if now - _GRAPHIC_LAST_ERROR_LOG >= 5.0:
                log(f"V2 wait-screen clear failed: {type(exc).__name__}: {exc}")
        _GRAPHIC_WAIT_SCREEN_CLEARED = True
    if now - _GRAPHIC_LAST_ERROR_LOG >= 5.0:
        log(f"V2 renderer unavailable; keeping the text fallback disabled: {GRAPHIC_UI_IMPORT_ERROR}")
        _GRAPHIC_LAST_ERROR_LOG = now


def _handle_v2_render_error(exc):
    """Blank instead of exposing the obsolete curses UI, then retry shortly."""
    global _GRAPHIC_UI_FAILED, _GRAPHIC_RENDER_RETRY_AFTER
    global _GRAPHIC_WAIT_SCREEN_CLEARED, _GRAPHIC_LAST_ERROR_LOG
    now = time.monotonic()
    _GRAPHIC_UI_FAILED = True
    _GRAPHIC_RENDER_RETRY_AFTER = now + 0.25
    if not _GRAPHIC_WAIT_SCREEN_CLEARED:
        try:
            pitv_framebuffer.clear_framebuffer()
        except Exception as clear_exc:
            log(f"V2 error-screen clear failed: {type(clear_exc).__name__}: {clear_exc}")
        _GRAPHIC_WAIT_SCREEN_CLEARED = True
    if now - _GRAPHIC_LAST_ERROR_LOG >= 5.0:
        log(f"V2 graphic render failed; keeping text fallback disabled and retrying: {exc!r}")
        for trace_line in traceback.format_exception(type(exc), exc, exc.__traceback__):
            for trace_part in trace_line.rstrip().splitlines():
                log(f"V2 traceback: {trace_part}")
        _GRAPHIC_LAST_ERROR_LOG = now


# Written once this process has really drawn the menu. rollback.sh compares it
# with the running service to decide whether an update came up properly.
MENU_READY_FILE = "/tmp/pitv-menu-ready"
_menu_ready_marked = False


def _mark_menu_ready():
    global _menu_ready_marked
    if _menu_ready_marked:
        return
    _menu_ready_marked = True
    try:
        with open(MENU_READY_FILE, "w", encoding="ascii") as handle:
            handle.write(str(os.getpid()))
    except OSError as exc:
        log(f"Could not write {MENU_READY_FILE}: {exc}")


def _mark_v2_render_success():
    """Clear failure state after the first successful complete graphical frame."""
    global _GRAPHIC_UI_FAILED, _GRAPHIC_RENDER_RETRY_AFTER
    global _GRAPHIC_WAIT_SCREEN_CLEARED, _GRAPHIC_LAST_ERROR_LOG
    _GRAPHIC_UI_FAILED = False
    _GRAPHIC_RENDER_RETRY_AFTER = 0.0
    _GRAPHIC_WAIT_SCREEN_CLEARED = False
    _GRAPHIC_LAST_ERROR_LOG = 0.0

try:
    UI_VERSION = str(pitv_state.read_value("UI_VERSION", "2")).strip()
except Exception:
    UI_VERSION = "2"
if UI_VERSION not in ("1", "2"):
    UI_VERSION = "2"

# ─────────────────────────────────────────────────────────────────────
# OPTIONAL DEPENDENCIES
# ─────────────────────────────────────────────────────────────────────

try:
    import evdev
    from evdev import ecodes, UInput
    EVDEV_OK = True
except ImportError:
    EVDEV_OK = False

# ChronosVer: vYYYY.MAJOR.MINOR.BUG
VERSION = "v2026.2.7.0"

# ─────────────────────────────────────────────────────────────────────
# LOG SYSTEM
# ─────────────────────────────────────────────────────────────────────

LOG_PATH          = "/tmp/pitv.log"
LOG_BUFFER: list  = []
LOG_MAX           = 200
log_visible       = False          # toggled by pressing Shift+F then 6
LOG_PANEL_LINES   = 3


def log(msg: str) -> None:
    entry = f"[{time.strftime('%H:%M:%S')}] {msg}"
    LOG_BUFFER.append(entry)
    if len(LOG_BUFFER) > LOG_MAX:
        LOG_BUFFER.pop(0)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(entry + "\n")
    except OSError:
        pass


def log_clear() -> None:
    LOG_BUFFER.clear()
    try:
        open(LOG_PATH, "w").close()
    except OSError:
        pass


log(f"Interface version {UI_VERSION} loaded")
if UI_VERSION == "2" and not GRAPHIC_UI_AVAILABLE:
    log(f"Graphical interface unavailable; using text fallback: {GRAPHIC_UI_IMPORT_ERROR}")


# ─────────────────────────────────────────────────────────────────────
# PIN / LOCKOUT SYSTEM
# ─────────────────────────────────────────────────────────────────────
#
# Locked games are opened with a personal PIN. PINs are managed from the CLI
# (`screen pin assign|list|remove|rename|revoke`) and stored per-person in
# PLAYER_PINS section in the central state file, so the log records WHO
# opened each game. EMERGENCY_PIN is the master that always works; it is read
# fresh on every check and set with `screen emergency set <code>`.

FREE_GAMES      = set()          # every game requires a PIN
OTP_MAX_FAILS   = 3
PIN_FILE        = "PLAYER_PINS"
LOCK_STATE_FILE = "LOCK_STATE"


def load_pins() -> dict:
    """Return permanent plus unexpired temporary player PINs."""
    try:
        return pitv_pins.load_all_pins()
    except Exception as exc:
        log(f"Could not load temporary player PINs: {type(exc).__name__}: {exc}")
        try:
            data = pitv_state.load_section("PLAYER_PINS", {})
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            return {}


def verify_pin(code: str):
    """Return the player's name for a valid PIN, 'Emergency' for the master
    code, or None. (Free games never reach here.)

    Comparisons are constant-time so a PIN can't be recovered a digit at a
    time by timing the keypad."""
    if not code:
        return None
    if pitv_secrets.check_emergency_code(code):
        return "Emergency"
    match = None
    for name, pin in load_pins().items():
        try:
            if hmac.compare_digest(code, pin):
                match = name      # no early return: every PIN costs the same
        except TypeError:
            continue              # a hand-edited, non-ASCII PIN — just skip it
    return match


def set_highscore_name(binary: str, who: str) -> None:
    """Make a game's high-score name the PIN owner's name instead of a stale
    default. Safe if the config is missing (does nothing). Handles lbreakouthd
    (Breakout), whose config is key=value with the active player on `player0=`."""
    name = "".join(c for c in who if c.isalnum())[:14] or "PLAYER"
    if binary in ("lbreakouthd", "lbreakout2"):
        cfg = os.path.expanduser("~/.lbreakouthd/lbreakouthd.conf")
        try:
            if not os.path.isfile(cfg):
                return
            out, changed = [], False
            for ln in open(cfg).read().splitlines():
                if ln.startswith("player0="):
                    out.append(f"player0={name}")
                    changed = True
                else:
                    out.append(ln)
            if changed:
                with open(cfg, "w") as f:
                    f.write("\n".join(out) + "\n")
                log(f"Breakout high-score name set to {name}")
        except Exception as e:
            log(f"set_highscore_name error: {e}")


# ─────────────────────────────────────────────────────────────────────
# GLOBAL STATE
# ─────────────────────────────────────────────────────────────────────

current_view        = "MENU"
fake_off_active     = False       # simulated TV-off: blank screen until Back
force_home_requested = False     # sticky until a blocking runner returns
selected_art_idx    = 0
selected_game_idx   = 0
selected_dur_idx    = 0

# V2 home navigation has independent focus for the carousel, shortcuts, recent
# games and top navigation. The carousel's animated position lives in pitv_tvui.
home_focus          = "carousel"
home_nav_selected   = 0
selected_recent_idx = 0

# Settings menu state (device data remains in pitv_state.py, not these globals).
settings_page = "ROOT"
settings_selected = 0
settings_authorized_until = 0.0
settings_pending_page = "ROOT"
settings_auth_entered = ""
settings_key_row = 0
settings_key_col = 0
settings_message = ""
settings_message_until = 0.0
settings_input_prompt = ""
settings_input_mode = "text"
settings_input_lowercase = False
settings_input_context = ""
settings_input_return_page = "ROOT"
settings_text = ""
settings_selected_name = ""
settings_selected_temporary = False
settings_confirm_action = ""
settings_confirm_label = ""
settings_confirm_return_page = "ROOT"
settings_bt_devices = []
settings_controller_cache_at = 0.0
settings_controller_cache = []
settings_log_lines = []
settings_log_scroll = 0
settings_busy = ""
settings_task_lock = threading.Lock()

active_art_type     = None
art_stop_time       = None
input_queue: list   = []
FIFO_PATH           = "/tmp/tv_menu.fifo"
should_clear_screen = False

# Keypad (OTP entry)
keypad_row     = 0
keypad_col     = 0
keypad_entered = ""
keypad_error   = ""

# Pending game launch (waiting for OTP)
pending_game_key = ""
pending_game_cmd: list = []
pending_game_2p  = False    # the pending game is 2-player → collect two PINs

imposter_count_options: list[int] = []
imposter_count_selected = 0
imposter_target_count = 0
imposter_pin_stage = 1
imposter_players: list[str] = []

# Tic-Tac-Toe mode selection
ttt_sel   = 0          # 0 = 1 player, 1 = 2 player
ttt_mode  = "2P"       # "1P" (vs computer) or "2P"
ttt_stage = 1          # which player's PIN we're collecting (2P)
ttt_p1    = ""         # player 1's name (2P)

# Lockout
otp_fail_count  = 0
system_locked   = False
lock_entered    = ""
lock_error      = ""
lock_fail_count = 0        # wrong tries on the lockout screen
hard_locked     = False    # escalated: emergency code failed 3x → full lockdown

# Controller scan trigger
_controller_scan_event = threading.Event()
_controller_scan_event.set()   # scan immediately on startup

# Controller joystick debounce
_last_joy_time: float = 0.0
_JOY_COOLDOWN         = 0.25

# How the controller listener should interpret input right now:
#   "MENU"          → D-pad/stick drive menu navigation (LEFT=back, RIGHT=select)
#   "GAME_EXTERNAL" → a subprocess game is running; movement is delivered by
#                     controller-to-keys.py (uinput), so suppress everything
#                     here except HOME so we don't inject BACK and kill the game
#   "GAME_INTERNAL" → the built-in snake is running; feed raw directions
#                     (UP/DOWN/LEFT/RIGHT) straight into the input queue
#   "KEYPAD"        → an OTP / lock keypad is on screen; D-pad and sticks
#                     navigate the grid (raw L/R/U/D), A=press, B=delete/back
controller_mode = "MENU"

KEYPAD_LAYOUT = [
    ["1", "2", "3"],
    ["4", "5", "6"],
    ["7", "8", "9"],
    ["DEL", "0", "OK"],
]

DURATION_OPTIONS = [
    ("Indefinite", None),
    ("30 Seconds", 30),
    ("1 Minute",   60),
    ("5 Minutes",  300),
]

# FIRE is rendered by libcaca in the real console. Let it auto-detect the
# terminal dimensions: the PiTV console font does not provide 40 text rows.
# CACA_DELAY=150000 µs → ~7 fps, much calmer on a TV than flat-out speed.
EXTERNAL_CMDS = {
    "FIRE": (["cacafire"], {"CACA_DELAY": "150000"}),
}

GAME_KEYS = {
    "SNAKE":       ["snake"],
    "TETRIS":      ["vitetris"],         # normal Tetris; its menu also has 2-player
    "INVADERS":    ["ninvaders"],
    "BREAKOUT":    ["lbreakouthd"],
    "SHOOTER":     ["chromium-bsu"],
    # ── added games (all PIN-locked like the rest) ──
    "MOONBUGGY":   ["moon-buggy"],       # retro jump-the-craters, high score
    "TYRIAN":      ["opentyrian"],       # classic vertical shmup, high score
    "SUPERTUX":    ["supertux2"],        # modern platformer (Mario-like)
    "BOULDERDASH": ["phear"],            # Boulder Dash clone (pkg cavezofphear)
    "2048":        ["2048"],             # modern slide-and-add number puzzle
    "SUDOKU":      ["nudoku"],           # ncurses Sudoku
    "MINESWEEPER": ["freesweep"],        # ncurses Minesweeper
    "CURSEOFWAR":  ["curseofwar"],       # fast ncurses real-time strategy vs AI
    "NETHACK":     ["nethack"],          # legendary roguelike (pkg nethack-console)
    "CRAWL":       ["crawl"],            # Dungeon Crawl Stone Soup roguelike
    "DOPEWARS":    ["dopewars"],         # buy-low/sell-high trading game, high score
}

# (label, cmd_list, game_key, is_2player)
GAME_OPTIONS = [
    # Imposter is first for testing; all other games are alphabetical.
    ("IMPOSTER",          ["imposter"],       "IMPOSTER",     False),
    ("2048",              ["2048"],           "2048",         False),
    ("BOULDER DASH",      ["phear"],          "BOULDERDASH",  False),
    ("BREAKOUT",          ["lbreakouthd"],    "BREAKOUT",     False),
    ("CURSE OF WAR",      ["curseofwar"],     "CURSEOFWAR",   False),
    ("DOPE WARS",         ["dopewars"],       "DOPEWARS",     False),
    ("DUNGEON CRAWL",     ["crawl"],          "CRAWL",        False),
    ("MINESWEEPER",       ["freesweep"],      "MINESWEEPER",  False),
    ("MOON BUGGY",        ["moon-buggy"],     "MOONBUGGY",    False),
    ("NETHACK",           ["nethack"],        "NETHACK",      False),
    ("NOUGHTS & CROSSES", ["noughts"],        "TICTACTOE",    True),
    ("SNAKE",             ["snake"],          "SNAKE",        False),
    ("SPACE INVADERS",    ["ninvaders"],      "INVADERS",     False),
    ("SPACE SHOOTER",     ["chromium-bsu"],   "SHOOTER",      False),
    ("SUPER TUX",         ["supertux2"],      "SUPERTUX",     False),
    ("TETRIS",            ["vitetris"],       "TETRIS",       True),
    ("TYRIAN",            ["opentyrian"],     "TYRIAN",       False),
]
# Debian's bsdgames/bastet/etc packages install into /usr/games, but the
# systemd service's default PATH (/usr/local/bin:/usr/bin:/bin) doesn't
# include it — shutil.which() alone will report every game as missing.
# Search these directories explicitly and cache the resolved absolute path.
_GAME_SEARCH_DIRS = [
    "/usr/games", "/usr/local/games",
    "/usr/bin", "/usr/local/bin", "/bin",
]
_binary_path_cache: dict = {}


def resolve_binary(name: str) -> str | None:
    """Return the absolute path to `name`, checking /usr/games etc, or None.

    Only *successful* resolutions are cached. A game installed while the menu
    is already running (the common case — you deploy, then `apt install`) must
    stop showing [N/A] on the very next render, so a miss is re-checked every
    call. That's just a handful of stat()s per game, negligible even on a Zero.
    Previously a miss was cached forever, so anything not yet installed when the
    menu first drew the games list stayed [N/A] until the service restarted —
    which is exactly why freshly-installed games looked missing."""
    cached = _binary_path_cache.get(name)
    if cached:
        return cached
    # PATH-based lookup first (fast path if PATH happens to be set right)
    found = shutil.which(name)
    if not found:
        for d in _GAME_SEARCH_DIRS:
            candidate = os.path.join(d, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                found = candidate
                break
    if found:
        _binary_path_cache[name] = found
    return found

ART_OPTIONS = [
    ("FIRE",          "FIRE",   "FIRE"),
    ("CLOCK + STARS", None,     "CLOCK"),
    ("MATRIX RAIN",   None,     "MATRIX"),
    ("STREAM MUSIC",  "MUSIC",  "MUSIC"),
    ("SCREEN MIRROR", "MIRROR", "MIRROR"),
    ("GAMES",         "GAMES",  "GAMES"),
]


# ─────────────────────────────────────────────────────────────────────
# CONTROLLER  (generic Bluetooth / USB gamepad via evdev)
# ─────────────────────────────────────────────────────────────────────

def _handle_controller_event(event) -> None:
    global _last_joy_time
    if not EVDEV_OK:
        return

    if _announcer.active:
        # Back or Home takes the announcement down; the paused game underneath
        # sees nothing.
        if (event.type == ecodes.EV_KEY and event.value == 1
                and event.code in (ecodes.BTN_SOUTH, ecodes.BTN_MODE)):
            _announcer.dismiss()
        return

    mode = controller_mode

    if event.type == ecodes.EV_KEY and event.value == 1:   # key-down only
        c = event.code

        # HOME button always returns to the main menu / exits a running game.
        if c == ecodes.BTN_MODE:
            input_queue.append("HOME")
            return

        if mode == "GAME_EXTERNAL":
            # Movement is injected by controller-to-keys.py as real key events.
            # If we also queued BACK/SELECT here the game would exit or the
            # inputs would double-fire, so ignore everything but HOME (above).
            return

        if mode in ("GAME_INTERNAL", "KEYPAD"):
            # Both want raw D-pad directions; only the face buttons differ.
            if c == ecodes.BTN_DPAD_UP:      input_queue.append("UP")
            elif c == ecodes.BTN_DPAD_DOWN:  input_queue.append("DOWN")
            elif c == ecodes.BTN_DPAD_LEFT:  input_queue.append("LEFT")
            elif c == ecodes.BTN_DPAD_RIGHT: input_queue.append("RIGHT")
            elif c == ecodes.BTN_EAST:       # Nintendo A → select/confirm
                # Keypad: press the highlighted key. Game (e.g. N+C): place mark.
                input_queue.append("SELECT")
            elif c == ecodes.BTN_SOUTH:      # Nintendo B → back (keypad: delete/exit)
                input_queue.append("BACK")
            elif c in (ecodes.BTN_THUMBL, ecodes.BTN_THUMBR):  # stick click → select
                input_queue.append("SELECT")
            elif c in (ecodes.BTN_TR, ecodes.BTN_TR2) and mode == "GAME_INTERNAL":
                input_queue.append("SPEED")   # R button: snake speeds up
            return

        # ── MENU navigation ──
        if c == ecodes.BTN_DPAD_UP:
            input_queue.append("UP")
        elif c == ecodes.BTN_DPAD_DOWN:
            input_queue.append("DOWN")
        elif c == ecodes.BTN_DPAD_LEFT:
            input_queue.append("BACK")       # D-pad LEFT  → back
        elif c == ecodes.BTN_DPAD_RIGHT:
            input_queue.append("SELECT")     # D-pad RIGHT → select

        elif c == ecodes.BTN_EAST:           # Nintendo A  → select
            input_queue.append("SELECT")
        elif c == ecodes.BTN_SOUTH:          # Nintendo B  → back
            input_queue.append("BACK")

        elif c in (ecodes.BTN_THUMBL, ecodes.BTN_THUMBR):  # stick click → select
            input_queue.append("SELECT")

        elif c == ecodes.BTN_START:          # + button → select
            input_queue.append("SELECT")

    elif event.type == ecodes.EV_ABS:
        # In GAME_EXTERNAL the mapper owns the sticks/D-pad entirely.
        if mode == "GAME_EXTERNAL":
            return

        game = mode in ("GAME_INTERNAL", "KEYPAD")   # raw L/R directions

        if event.code == ecodes.ABS_HAT0Y:
            if event.value == -1:
                input_queue.append("UP")
            elif event.value == 1:
                input_queue.append("DOWN")
        elif event.code == ecodes.ABS_HAT0X:
            if event.value == -1:
                input_queue.append("LEFT" if game else "BACK")   # hat LEFT
            elif event.value == 1:
                input_queue.append("RIGHT" if game else "SELECT") # hat RIGHT
        elif event.code in (ecodes.ABS_Y, ecodes.ABS_X):
            # Left joystick, debounced so a held stick doesn't flood the queue.
            now = time.time()
            if now - _last_joy_time < _JOY_COOLDOWN:
                return
            if event.code == ecodes.ABS_Y:
                if event.value < -8000:
                    input_queue.append("UP");   _last_joy_time = now
                elif event.value > 8000:
                    input_queue.append("DOWN"); _last_joy_time = now
            else:  # ABS_X — horizontal only steers a game (menus have no L/R nav)
                if not game:
                    return
                if event.value < -8000:
                    input_queue.append("LEFT");  _last_joy_time = now
                elif event.value > 8000:
                    input_queue.append("RIGHT"); _last_joy_time = now


def listen_controllers() -> None:
    """
    Scans for gamepads on startup, or whenever triggered by
    'screen controller' / SCAN_CONTROLLER (crontab handles periodic
    retriggering — this listener itself does not auto-retry).
    Rescans only when a monitored device actually disappears.
    IMU/audio/HDMI devices are excluded.
    """
    if not EVDEV_OK:
        log("evdev not installed — no controller support")
        return

    EXCLUDE = ("(imu)", "motion", "sensor", "accel", "gyro",
               "hdmi", "jack", "audio", "sound")
    INCLUDE = ("controller", "gamepad", "joystick", "joypad",
               "xbox", "playstation", "dualshock", "8bitdo")

    def _is_gamepad(dev) -> bool:
        name = dev.name.lower()
        if any(x in name for x in EXCLUDE):
            return False
        if any(x in name for x in INCLUDE):
            return True
        caps = dev.capabilities()
        if ecodes.EV_ABS in caps and ecodes.EV_KEY in caps:
            btns = {c for c in caps.get(ecodes.EV_KEY, [])
                    if isinstance(c, int) and c >= 304}
            if len(btns) >= 4:
                return True
        return False

    def _scan():
        found = {}
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
                if _is_gamepad(dev):
                    found[path] = dev
                    log(f"Gamepad: {dev.name} at {path}")
                else:
                    dev.close()
            except Exception:
                pass
        return found

    log("Controller listener ready")

    while True:
        _controller_scan_event.wait()
        _controller_scan_event.clear()
        log("Scanning for controllers (60 s)…")

        deadline = time.time() + 60
        gamepads = {}
        while time.time() < deadline and not gamepads:
            gamepads = _scan()
            if not gamepads:
                time.sleep(3)

        if not gamepads:
            log("No controller found — waiting for next 'screen controller' trigger")
            continue

        log(f"Monitoring {len(gamepads)} controller(s)")
        try:
            sel       = selectors.DefaultSelector()
            monitored = set(gamepads.keys())
            for dev in gamepads.values():
                sel.register(dev, selectors.EVENT_READ)

            while True:
                ready = sel.select(timeout=1)

                # Only rescan if one of OUR devices disappeared
                current = set(evdev.list_devices())
                if not monitored.issubset(current):
                    log("Controller disconnected — rescanning")
                    sel.close()
                    for d in gamepads.values():
                        try: d.close()
                        except Exception: pass
                    _controller_scan_event.set()
                    break

                for key, _ in ready:
                    try:
                        for event in key.fileobj.read():
                            _handle_controller_event(event)
                    except Exception:
                        pass

        except Exception as e:
            log(f"Controller error: {e}")
            for d in gamepads.values():
                try: d.close()
                except Exception: pass
            _controller_scan_event.set()
            time.sleep(1)


# ─────────────────────────────────────────────────────────────────────
# INPUT LISTENERS  (FIFO + CEC remote)
# ─────────────────────────────────────────────────────────────────────

def listen_fifo():
    global fake_off_active, force_home_requested
    if os.path.exists(FIFO_PATH):
        try: os.remove(FIFO_PATH)
        except Exception: pass
    try:
        os.mkfifo(FIFO_PATH)
        # 0660, not 0666: the FIFO is a command channel into the menu (and into
        # a running game, as keystrokes). Only the PiTV user and its group —
        # the `screen` CLI, remote.py and the two portals, which all run as
        # that user — have any business writing it.
        os.chmod(FIFO_PATH, 0o660)
    except Exception:
        pass

    while True:
        try:
            with open(FIFO_PATH, "r") as fifo:
                for line in fifo:
                    raw = line.strip()
                    cmd = raw.upper()

                    if cmd == "CLEAR_FORCE":
                        # Stop the current activity and force the home menu.
                        # Keep this request set while a blocking game unwinds.
                        # Clear input leases so they cannot swallow the exit.
                        force_home_requested = True
                        fake_off_active = False
                        _clear_web_pin_lease()
                        _clear_web_keyboard_lease()
                        input_queue.clear()
                        input_queue.append("HOME")
                        log("Forced clear: returning to home menu")
                        continue

                    if cmd == "FAKE_OFF":
                        # Stop active games/screensavers, then keep the frame
                        # buffer blank until the user presses Back/Home.
                        force_home_requested = False
                        fake_off_active = True
                        _clear_web_pin_lease()
                        _clear_web_keyboard_lease()
                        input_queue.clear()
                        input_queue.append("HOME")
                        log("Fake screen off: blank until Back")
                        continue

                    if cmd == "LOG_CLEAR":
                        log_clear()
                        continue
                    if cmd == "SETTINGS":
                        # Opening Settings during a running console game is
                        # ignored rather than injecting an unknown command.
                        if controller_mode != "GAME_EXTERNAL":
                            input_queue.append("OPEN_SETTINGS")
                        continue
                    if cmd == "SCAN_CONTROLLER":
                        log("Controller scan triggered")
                        _controller_scan_event.set()
                        continue

                    # HomeKit (homebridge-pitv-tv) power control. Routed through
                    # here — not called by Homebridge directly — because this
                    # process owns the CEC bus, so cec-cmd.sh can free and reuse
                    # it regardless of which user Homebridge runs as.
                    if cmd in ("TV_ON", "TV_OFF"):
                        # Power-only request: do not broadcast Active Source or
                        # select HDMI 2. The TV may be showing Sky or another input.
                        # The CEC listener corrects state if the TV disagrees.
                        log(f"TV power request: {cmd}")
                        _set_tv_power("on" if cmd == "TV_ON" else "off")
                        _run_cec_cmd("on 0" if cmd == "TV_ON" else "standby 0")
                        continue

                    # `screen joke on|off` — the same prank the Home switch arms.
                    if cmd in ("JOKE_ON", "JOKE_OFF"):
                        _set_joke_mode(cmd == "JOKE_ON")
                        continue

                    # Guest pairing: PAIR_SHOW puts the code up on the TV (the
                    # portal's "show me the code" button); PAIR_ON/PAIR_OFF
                    # turn the whole mechanism on or off.
                    if cmd == "PAIR_SHOW":
                        pair_show()
                        continue

                    if cmd.startswith("ANNOUNCE "):
                        _handle_announce_command(raw)
                        continue
                    if cmd == "ANNOUNCE_CLEAR":
                        _announcer.dismiss()
                        continue

                    # Admin portal: briefly display a validated player PIN.
                    if cmd.startswith("PIN_SHOW "):
                        parts = raw.split(" ", 2)
                        if len(parts) == 3 and len(parts[1]) == 6 and parts[1].isdigit():
                            show_player_pin(parts[1], parts[2])
                        else:
                            log("Rejected malformed PIN_SHOW command")
                        continue

                    # Sky Q. SKY_ON/SKY_OFF flip the master switch (off by
                    # default); "SKY <TOKEN>" is one button press, and does
                    # nothing at all while the switch is off.
                    if cmd.startswith("SKY_ON"):
                        parts = cmd.split()
                        la  = parts[1] if len(parts) > 1 and parts[1].isdigit() else None
                        alw = "ALWAYS" in parts
                        _set_sky_mode(True, logical=la, always=alw)
                        continue
                    if cmd == "SKY_OFF":
                        _set_sky_mode(False)
                        continue
                    if cmd in ("SKY_POWER_ON", "SKY_POWER_OFF"):
                        sky_power(cmd.endswith("_ON"))
                        continue
                    if cmd.startswith("SKY "):
                        sky_key(cmd[4:].strip())
                        continue

                    # `screen unlock authorise <code>` clears a hard lockdown.
                    if cmd.startswith("UNLOCK "):
                        code = raw.split(" ", 1)[1].strip() if " " in raw else ""
                        if hard_locked and pitv_secrets.check_emergency_code(code):
                            _clear_hardlock()
                        else:
                            log("UNLOCK rejected")
                        continue

                    # PIN-keypad digits are separate from external-game text input.
                    # They are accepted only for the current prompt and its first claimant.
                    if raw[:7].upper() == "PINKEY ":
                        parts = raw.split()
                        if len(parts) == 4 and _web_pin_token_valid(parts[1], parts[2]):
                            key = parts[3].upper()
                            if key in {"DEL", "OK"} or (len(key) == 1 and key in "0123456789"):
                                input_queue.append(("WEB_PIN", parts[1], parts[2], key))
                        continue

                    # The web keyboard includes its unguessable lease token on
                    # every command. Only the current lease holder's input may
                    # be injected, so SSH remote typing cannot compete for input.
                    if raw[:8].upper() == "WEBTYPE ":
                        parts = raw.split(" ", 2)
                        if (controller_mode == "GAME_EXTERNAL" and len(parts) == 3
                                and _web_keyboard_token_valid(parts[1])):
                            for ch in parts[2]:
                                _inject_char(ch)
                        continue

                    if raw[:12].upper() == "WEBTYPE_KEY ":
                        parts = raw.split()
                        if (controller_mode == "GAME_EXTERNAL" and len(parts) == 3
                                and _web_keyboard_token_valid(parts[1])):
                            key = parts[2].upper()
                            if key in ("ENTER", "SPACE", "TAB", "ESC", "BKSP"):
                                _remote_inject(key)
                        continue

                    # Non-browser typing still works normally when no browser
                    # owns the keyboard, but it cannot bypass an active lease.
                    # Never log text itself because it may be private.
                    if raw[:9].upper() == "TYPE_KEY ":
                        if (controller_mode == "GAME_EXTERNAL"
                                and not _web_keyboard_claim_active()):
                            key = raw[9:].strip().upper()
                            if key in ("ENTER", "SPACE", "TAB", "ESC", "BKSP"):
                                _remote_inject(key)
                        continue

                    if raw[:5].upper() == "TYPE " and len(raw) > 5:
                        if (controller_mode == "GAME_EXTERNAL"
                                and not _web_keyboard_claim_active()):
                            for ch in raw[5:]:
                                _inject_char(ch)
                        continue

                    log(f"FIFO: {raw[:60]}")

                    # HOME/CLEAR are always menu-level (HOME quits a game). Other
                    # keys drive a running external game via uinput injection, and
                    # otherwise feed the menu / built-in games through input_queue.
                    if cmd == "CLEAR":
                        input_queue.append(cmd)
                    elif cmd in ("HOME", "UP", "DOWN", "LEFT", "RIGHT",
                                 "SELECT", "BACK", "PLAY", "ENTER", "SPEED"):
                        # Same routing as the Apple remote: a running game, the
                        # Sky box if that's what's on screen, else the menu.
                        route_remote_key(cmd)
                    elif (controller_mode == "GAME_EXTERNAL" and cmd in
                          ("SPACE", "TAB", "ESC", "BKSP")
                          and not _web_keyboard_claim_active()):
                        _remote_inject(cmd)
                    elif cmd.startswith("RUN "):
                        parts   = raw.split(" ", 3)
                        art_key = parts[1].upper() if len(parts) > 1 else ""
                        dur_str = parts[2].upper() if len(parts) > 2 else "INDEFINITE"
                        payload = parts[3]         if len(parts) > 3 else ""
                        try:
                            dur = None if dur_str == "INDEFINITE" else int(dur_str)
                        except ValueError:
                            dur = None
                        input_queue.append(("DIRECT_RUN", art_key, dur, payload))
        except Exception:
            time.sleep(0.2)


TV_STATE_FILE  = "/tmp/pitv-tv-state"
TV_INPUT_FILE  = "/tmp/pitv-tv-input"
TV_UI_STATE_FILE = "/tmp/pitv-ui-state"
GAME_STATE_FILE = "/tmp/pitv-game-state"
PIN_ENTRY_STATE_FILE = "/tmp/pitv-pin-entry-state"
PIN_ENTRY_LEASE_PATH = os.path.join(os.path.expanduser("~/.pitv"), "pin-entry-lease.json")
PIN_ENTRY_GUARD_PATH = os.path.join(os.path.expanduser("~/.pitv"), "pin-entry-lease.lock")

_pin_prompt_signature = None
_pin_prompt_event_id = None
_pin_prompt_started_at = 0.0
_pin_state_last = None


def _set_external_game_state(active: bool) -> None:
    """Tell the local web portals when an external game can accept typing."""
    try:
        with open(GAME_STATE_FILE, "w", encoding="ascii") as f:
            f.write("on" if active else "off")
    except OSError:
        pass


tv_power_state = "unknown"
tv_input_phys  = None
# Describes the PiTV interface, not the operating-system power state.
tv_ui_state = "starting"
# True while the PiTV interface is in its low-activity TV-standby state. The
# CEC listener and command/control services intentionally remain available so
# that a TV-on event can wake the interface without rebooting the Raspberry Pi.
tv_power_sleeping = False


def _set_tv_ui_state(state, *, force=False):
    """Publish the UI state for the read-only screen status command."""
    global tv_ui_state
    state = str(state).strip().lower()
    if state not in {"starting", "active", "sleeping"}:
        state = "unknown"
    if not force and state == tv_ui_state:
        return
    tv_ui_state = state
    try:
        with open(TV_UI_STATE_FILE, "w", encoding="ascii") as handle:
            handle.write(state)
    except OSError:
        pass


def _set_tv_power(state):
    """Publish the TV state and gracefully stop foreground activity on standby.

    This function is called by the persistent CEC listener for physical-remote
    changes and by the signed Homebridge/CLI command paths. It never shuts down
    the Raspberry Pi or stops the listener required to wake PiTV again.
    """
    global tv_power_state
    previous = tv_power_state
    if state != previous:
        tv_power_state = state
        log(f"TV power -> {state}")
        if state == "off":
            # Give games, mirroring and screensavers their normal exit signal.
            # The main loop will then blank the display and enter low-activity
            # sleep while CEC, web control and Homebridge stay available.
            input_queue[:] = ["HOME"]
    try:
        with open(TV_STATE_FILE, "w") as f:
            f.write(state)
    except OSError:
        pass


def _set_tv_input(phys):
    """Record the TV's active input (physical address like '10:00') from CEC
    Active-Source traffic, so the Home app's input selection tracks reality —
    otherwise re-picking the input HomeKit already thinks is active does
    nothing, and you have to toggle back and forth."""
    global tv_input_phys
    if phys != tv_input_phys:
        tv_input_phys = phys
        log(f"TV input -> {phys}")
    try:
        with open(TV_INPUT_FILE, "w") as f:
            f.write(phys)
    except OSError:
        pass


def listen_cec_remote():
    while True:
        try:
            proc = subprocess.Popen(
                ["cec-client", "-d", "8"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )

            def _poll_power(p):
                # Ask the TV its power status every few seconds so a change made
                # with the physical remote gets noticed.
                while p.poll() is None:
                    try:
                        p.stdin.write("pow 0\n"); p.stdin.flush()
                    except Exception:
                        return
                    time.sleep(5)
            threading.Thread(target=_poll_power, args=(proc,), daemon=True).start()

            for line in iter(proc.stdout.readline, ""):
                low = line.lower()
                if "key pressed:" in line:
                    key = line.split("key pressed:")[1].strip().split(" ")[0].lower()
                    log(f"CEC: {key}")
                    if   key == "up":                        input_queue.append("UP")
                    elif key == "down":                      input_queue.append("DOWN")
                    elif key == "left":                      input_queue.append("LEFT")
                    elif key == "right":                     input_queue.append("RIGHT")
                    elif key in ("select","enter"):          input_queue.append("SELECT")
                    elif key in ("exit","back","clear","return"): input_queue.append("BACK")
                # ── TV power state (from the pow poll or the TV's own reports) ──
                # Power reports update state only. Do not emit Active Source or
                # Set Stream Path on wake; the TV must keep its current HDMI input.
                elif "power status:" in low:
                    if "standby" in low:   _set_tv_power("off")
                    elif "on" in low:      _set_tv_power("on")
                elif ":90:00" in low:      _set_tv_power("on")    # report power: on
                elif ":90:01" in low:      _set_tv_power("off")   # report power: standby
                else:
                    # Active Source (opcode 0x82) tells us the current input.
                    m = re.search(r":82:([0-9a-f]{2}:[0-9a-f]{2})", low)
                    if m:
                        _set_tv_input(m.group(1))
            proc.wait()
        except Exception:
            pass
        time.sleep(1)


CEC_UDP_PORT = 8129
# Whitelisted raw CEC frame, e.g. "tx 4f:82:10:00" (used for input switching).
_CEC_TX_RE = re.compile(r"^tx([ ][0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2})*)+$")


# ─────────────────────────────────────────────────────────────────────
# SKY Q REMOTE  (off by default — `screen sky on`)
# ─────────────────────────────────────────────────────────────────────
#
# The Sky Q box sits on the same HDMI-CEC bus as everything else, so the Pi can
# drive it by sending User Control frames (opcode 0x44 pressed, 0x45 released)
# to the box's logical address. That means the Apple Home / Control Centre
# remote AND the web portal's D-pad can drive Sky, with no extra hardware.
#
# Sky needs "Control other devices"/HDMI-CEC enabled in its own settings
# (Settings -> Setup -> Preferences) for any of this to land.
#
# OFF by default: nothing is sent to the Sky box until `screen sky on`.
SKY_STATE_FILE  = "SKY_SETTINGS"
SKY_SRC_LA      = 1        # the Pi — libcec registers as Recorder 1
SKY_DEFAULT_LA  = 3        # Sky Q as Tuner 1; `screen sky on <la>` overrides
SKY_INPUT_PHYS  = "10:00"  # Sky on HDMI 1 (matches the `screen change` map)
PITV_INPUT_PHYS = "20:00"  # the Pi on HDMI 2

# CEC User Control codes (CEC 1.4, "UI command"). Only these are ever sent —
# a token that isn't in this table is dropped rather than passed through.
SKY_KEYS = {
    "UP": 0x01, "DOWN": 0x02, "LEFT": 0x03, "RIGHT": 0x04,
    "SELECT": 0x00, "OK": 0x00, "ENTER": 0x2B,
    "BACK": 0x0D,                      # Sky's "back up"
    "SKY": 0x09,                       # root menu = the Sky button
    "GUIDE": 0x53,                     # TV Guide
    "INFO": 0x35, "SPEED": 0x35,       # SPEED = the Apple remote's "i" button
    "TEXT": 0x0B,
    "PLAY": 0x44, "PAUSE": 0x46, "STOP": 0x45, "RECORD": 0x47,
    "REWIND": 0x48, "FORWARD": 0x49,
    "CH_UP": 0x30, "CH_DOWN": 0x31, "CH_PREV": 0x32,
    "RED": 0x72, "GREEN": 0x73, "YELLOW": 0x74, "BLUE": 0x71,
    **{str(d): 0x20 + d for d in range(10)},          # 0-9
}


def _load_sky() -> dict:
    """Read fresh every time so `screen sky on` applies without a restart."""
    try:
        d = pitv_state.load_section("SKY_SETTINGS", {})
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {}


def _save_sky(d: dict) -> None:
    try:
        pitv_state.save_section("SKY_SETTINGS", d)
    except Exception as exc:
        log(f"Could not save central Sky settings: {exc}")


def _sky_enabled() -> bool:
    return bool(_load_sky().get("enabled"))


def _sky_routes_keys() -> bool:
    """Should a plain nav key (Apple remote, portal D-pad) drive Sky instead of
    the PiTV menu right now?

    Only when Sky mode is on AND the TV is actually showing the Sky input, so
    the one remote drives whatever is on screen and the menu never becomes
    undrivable. `screen sky on always` pins it to Sky for a box whose input
    never reports over CEC."""
    d = _load_sky()
    if not d.get("enabled"):
        return False
    return bool(d.get("always")) or tv_input_phys == SKY_INPUT_PHYS


def _set_sky_mode(on: bool, logical=None, always=None) -> dict:
    d = _load_sky()
    d["enabled"] = bool(on)
    if logical is not None:
        d["logical"] = int(logical)
    if always is not None:
        d["always"] = bool(always)
    d.setdefault("logical", SKY_DEFAULT_LA)
    d.setdefault("always", False)
    _save_sky(d)
    log(f"Sky Q control {'ON' if on else 'OFF'} "
        f"(device {d['logical']}, always={d['always']})")
    return d


def sky_key(token: str) -> bool:
    """Send one Sky button press. Returns False if Sky mode is off or the token
    isn't one we know — nothing is ever sent to the bus in that case."""
    d = _load_sky()
    if not d.get("enabled"):
        return False
    code = SKY_KEYS.get(token.upper())
    if code is None:
        return False
    la = int(d.get("logical", SKY_DEFAULT_LA)) & 0xF
    hdr = f"{SKY_SRC_LA:X}{la:X}"
    # Press and release in ONE cec-client run: cec-cmd.sh pipes the string in,
    # so a newline gives us both frames without paying the bus-handover cost
    # twice (which would make the remote feel half as responsive).
    _run_cec_cmd(f"tx {hdr}:44:{code:02X}\ntx {hdr}:45")
    log(f"Sky: {token.upper()} -> {hdr}:44:{code:02X}")
    return True


# Tokens the remote / portal / CLI may put into the menu queue.
REMOTE_MENU_NAV = {"UP", "DOWN", "LEFT", "RIGHT", "SELECT", "BACK", "SPEED"}


def _web_keyboard_claim_active() -> bool:
    """Whether a browser currently owns exclusive input for an external game."""
    try:
        with open(GAME_STATE_FILE, "r", encoding="ascii") as f:
            if f.read().strip() != "on":
                return False
    except OSError:
        return False
    path = os.path.join(os.path.expanduser("~/.pitv"), "remote-keyboard-lease.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            lease = json.load(f)
        return float(lease.get("expires_at", 0)) > time.time()
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _web_keyboard_token_valid(token: str) -> bool:
    """Validate a browser's per-lease token before injecting its text."""
    if not token or not _web_keyboard_claim_active():
        return False
    path = os.path.join(os.path.expanduser("~/.pitv"), "remote-keyboard-lease.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            lease = json.load(f)
        return (float(lease.get("expires_at", 0)) > time.time()
                and hmac.compare_digest(str(lease.get("token", "")), token))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _clear_web_keyboard_lease(owner_admin=None) -> None:
    """Release browser keyboard ownership safely, optionally for guests only."""
    state_dir = os.path.expanduser("~/.pitv")
    lock_path = os.path.join(state_dir, "remote-keyboard-lease.lock")
    lease_path = os.path.join(state_dir, "remote-keyboard-lease.json")
    try:
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            remove = owner_admin is None
            if not remove:
                try:
                    with open(lease_path, "r", encoding="utf-8") as f:
                        lease = json.load(f)
                    remove = lease.get("owner_admin") is owner_admin
                except (FileNotFoundError, ValueError, TypeError, AttributeError):
                    remove = False
            if remove:
                try:
                    os.unlink(lease_path)
                except FileNotFoundError:
                    pass
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    except OSError as e:
        log(f"Could not clear phone keyboard lease: {e}")


def _read_pin_entry_state() -> dict:
    """Read only the public status of the on-TV PIN prompt, never the PIN."""
    try:
        with open(PIN_ENTRY_STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {"active": False}
    except (OSError, ValueError, TypeError):
        return {"active": False}


def _clear_web_pin_lease(owner_admin=None) -> None:
    """Clear exclusive phone PIN input, optionally only for a specified role."""
    try:
        os.makedirs(os.path.dirname(PIN_ENTRY_LEASE_PATH), mode=0o700, exist_ok=True)
        fd = os.open(PIN_ENTRY_GUARD_PATH, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            remove = owner_admin is None
            if not remove:
                try:
                    with open(PIN_ENTRY_LEASE_PATH, "r", encoding="utf-8") as f:
                        lease = json.load(f)
                    remove = lease.get("owner_admin") is owner_admin
                except (OSError, ValueError, TypeError, AttributeError):
                    remove = False
            if remove:
                try:
                    os.unlink(PIN_ENTRY_LEASE_PATH)
                except FileNotFoundError:
                    pass
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    except OSError as e:
        log(f"Could not clear phone PIN lease: {e}")


def _web_pin_claim_active() -> bool:
    """True only while the current TV PIN prompt has a live phone claimant."""
    state = _read_pin_entry_state()
    if not state.get("active") or not state.get("event_id"):
        return False
    try:
        with open(PIN_ENTRY_LEASE_PATH, "r", encoding="utf-8") as f:
            lease = json.load(f)
        valid = (float(lease.get("expires_at", 0)) > time.time()
                 and hmac.compare_digest(str(lease.get("event_id", "")),
                                         str(state.get("event_id", ""))))
        if not valid:
            return False
        if not bool(lease.get("owner_admin")):
            try:
                with open("/tmp/pitv-guest-mode", "r", encoding="ascii") as f:
                    if f.read().strip().lower() != "on":
                        return False
            except OSError:
                return False
            try:
                with open("/tmp/pitv-guest-lock", "r", encoding="ascii") as f:
                    if f.read().strip().lower() == "on":
                        return False
            except OSError:
                pass
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _web_pin_token_valid(token: str, event_id: str) -> bool:
    """Validate a phone's token against both the lease and current PIN prompt."""
    if not token or not event_id or not _web_pin_claim_active():
        return False
    try:
        with open(PIN_ENTRY_LEASE_PATH, "r", encoding="utf-8") as f:
            lease = json.load(f)
        state = _read_pin_entry_state()
        return (bool(state.get("active"))
                and float(lease.get("expires_at", 0)) > time.time()
                and hmac.compare_digest(str(lease.get("token", "")), token)
                and hmac.compare_digest(str(lease.get("event_id", "")), event_id)
                and hmac.compare_digest(str(state.get("event_id", "")), event_id))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _publish_pin_entry_state() -> None:
    """Publish state transitions and digit counts for the phone numpad UI."""
    global _pin_prompt_signature, _pin_prompt_event_id
    global _pin_prompt_started_at, _pin_state_last

    active = current_view == "KEYPAD"
    if active:
        two_player = (
            (pending_game_key == "TICTACTOE" and ttt_mode == "2P")
            or (pending_game_key != "TICTACTOE" and pending_game_2p)
        )
        player = (imposter_pin_stage if pending_game_key == "IMPOSTER"
                  else ttt_stage if two_player else 0)
        signature = (pending_game_key, player)
        if signature != _pin_prompt_signature:
            _clear_web_pin_lease()
            _pin_prompt_signature = signature
            _pin_prompt_event_id = secrets.token_urlsafe(12)
            _pin_prompt_started_at = time.time()
        title = next((label for label, _cmd, key, _two in GAME_OPTIONS
                      if key == pending_game_key), pending_game_key.replace("_", " "))
        payload = {
            "active": True,
            "event_id": _pin_prompt_event_id,
            "started_at": _pin_prompt_started_at,
            "title": title,
            "player": player,
            "count": len(keypad_entered),
            "error": keypad_error,
        }
    else:
        if _pin_prompt_signature is not None:
            _clear_web_pin_lease()
        _pin_prompt_signature = None
        _pin_prompt_event_id = None
        _pin_prompt_started_at = 0.0
        payload = {"active": False}

    if payload == _pin_state_last:
        return
    tmp = PIN_ENTRY_STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, PIN_ENTRY_STATE_FILE)
        _pin_state_last = payload
    except OSError as e:
        log(f"Could not publish phone PIN state: {e}")



def _imposter_local_ip() -> str:
    try:
        r=subprocess.run(["ip","-o","-4","route","get","1.1.1.1"],capture_output=True,text=True,timeout=2,check=False)
        m=re.search(r"\bsrc\s+(\d{1,3}(?:\.\d{1,3}){3})",r.stdout)
        if m and not m.group(1).startswith("127."): return m.group(1)
    except Exception: pass
    try:
        r=subprocess.run(["hostname","-I"],capture_output=True,text=True,timeout=2,check=False)
        for ip in r.stdout.split():
            if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}",ip) and not ip.startswith("127."): return ip
    except Exception: pass
    return "pitv.local"


IMPOSTER_JOIN_IMAGE = "/tmp/pitv-imposter-join.png"


def _imposter_render_join_image(url, joined, total):
    """Generate a genuine QR PNG containing the QR code and join-screen text.

    It is rendered as image pixels, not terminal characters or curses half-blocks.
    The initial PNG and framebuffer buffer are prepared before the final player PIN.
    """
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M
        from PIL import Image, ImageDraw, ImageFont

        width, height = 1280, 720
        canvas = Image.new("RGB", (width, height), (9, 17, 31))
        draw = ImageDraw.Draw(canvas)

        font_dir = "/usr/share/fonts/truetype/dejavu"
        def load_font(filename, size):
            try:
                return ImageFont.truetype(os.path.join(font_dir, filename), size)
            except OSError:
                return ImageFont.load_default()

        title_font = load_font("DejaVuSans-Bold.ttf", 34)
        subtitle_font = load_font("DejaVuSans.ttf", 19)
        count_font = load_font("DejaVuSans-Bold.ttf", 25)
        detail_font = load_font("DejaVuSans.ttf", 18)
        url_font = load_font("DejaVuSans.ttf", 15)

        def centered(text, y, font, fill):
            text = str(text)
            bounds = draw.textbbox((0, 0), text, font=font)
            text_width = bounds[2] - bounds[0]
            draw.text(((width - text_width) // 2, y), text, font=font, fill=fill)

        qr = qrcode.QRCode(
            version=None,
            error_correction=ERROR_CORRECT_M,
            box_size=16,
            border=4,
        )
        qr.add_data(url)
        qr.make(fit=True)
        qr_image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
        qr_size = 520
        qr_image = qr_image.resize((qr_size, qr_size), resample=Image.Resampling.NEAREST)
        canvas.paste(qr_image, ((width - qr_size) // 2, 94))

        centered("IMPOSTER — SCAN TO JOIN", 17, title_font, (255, 255, 255))
        centered("Each player scans with their phone camera, then enters their own PIN.", 59,
                 subtitle_font, (174, 218, 255))
        centered(f"Players connected: {joined}/{total}", 621, count_font, (151, 255, 188))
        centered("Enter your PIN again on the page to receive your private role and word.", 654,
                 detail_font, (224, 233, 246))
        centered(url, 690, url_font, (158, 177, 204))

        temporary = f"{IMPOSTER_JOIN_IMAGE}.{os.getpid()}.{threading.get_ident()}.tmp"
        canvas.save(temporary, format="PNG", optimize=False, compress_level=1)
        os.replace(temporary, IMPOSTER_JOIN_IMAGE)
        return IMPOSTER_JOIN_IMAGE
    except Exception as e:
        log(f"Imposter PNG generation failed: {e}")
        try:
            if "temporary" in locals() and os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass
        return None



_imposter_preparation_lock = threading.Lock()
_imposter_preparation = None



def _imposter_update_join_count(joined: int, total: int):
    """Redraw only the player-count text in the saved PNG; never rebuild its QR."""
    try:
        from PIL import Image, ImageDraw, ImageFont

        with Image.open(IMPOSTER_JOIN_IMAGE) as opened:
            canvas = opened.convert("RGB")
        draw = ImageDraw.Draw(canvas)
        font_dir = "/usr/share/fonts/truetype/dejavu"
        try:
            font = ImageFont.truetype(os.path.join(font_dir, "DejaVuSans-Bold.ttf"), 25)
        except OSError:
            font = ImageFont.load_default()
        draw.rectangle((0, 615, 1279, 653), fill=(9, 17, 31))
        text = f"Players connected: {joined}/{total}"
        bounds = draw.textbbox((0, 0), text, font=font)
        text_width = bounds[2] - bounds[0]
        draw.text(((1280 - text_width) // 2, 621), text, font=font, fill=(151, 255, 188))
        temporary = f"{IMPOSTER_JOIN_IMAGE}.{os.getpid()}.{threading.get_ident()}.tmp"
        canvas.save(temporary, format="PNG", optimize=False, compress_level=1)
        os.replace(temporary, IMPOSTER_JOIN_IMAGE)
        return IMPOSTER_JOIN_IMAGE
    except Exception as e:
        log(f"Imposter player-count PNG update failed: {type(e).__name__}: {e}")
        try:
            if "temporary" in locals() and os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass
        return None


def _imposter_prepare_join_screen(total: int) -> None:
    """Prepare the game's QR PNG and packed framebuffer before the final PIN."""
    global _imposter_preparation
    game_id = secrets.token_urlsafe(9)
    url = f"http://{_imposter_local_ip()}:8080/imposter/join?g={game_id}"
    item = {
        "game_id": game_id, "url": url, "total": int(total),
        "image_path": None, "prepared": None, "error": None, "thread": None,
    }
    with _imposter_preparation_lock:
        _imposter_preparation = item

    def prepare():
        started = time.monotonic()
        try:
            image_path = _imposter_render_join_image(url, 0, int(total))
            if not image_path:
                raise RuntimeError("QR PNG generation returned no image.")
            frame = pitv_framebuffer.prepare_png(image_path, "/dev/fb0")
            with _imposter_preparation_lock:
                if _imposter_preparation is item:
                    item["image_path"] = image_path
                    item["prepared"] = frame
            log(f"Imposter QR pre-render ready before PIN completion in {time.monotonic()-started:.2f}s")
        except Exception as e:
            with _imposter_preparation_lock:
                if _imposter_preparation is item:
                    item["error"] = f"{type(e).__name__}: {e}"
            log(f"Imposter QR pre-render failed: {type(e).__name__}: {e}")

    thread = threading.Thread(target=prepare, name="pitv-imposter-qr-prepare", daemon=True)
    item["thread"] = thread
    thread.start()
    log(f"Imposter QR pre-render started for {int(total)} players")


def _imposter_start_join_image(stdscr, image_path, prepared=None):
    """Draw the generated PNG directly to /dev/fb0 without launching fbi."""
    if not os.path.exists("/dev/fb0"):
        log("Imposter QR cannot be displayed: /dev/fb0 does not exist.")
        return None
    if not os.access("/dev/fb0", os.R_OK | os.W_OK):
        log("Imposter QR cannot write to /dev/fb0; inspect its permissions and the PiTV service groups.")
        return None

    try:
        # Stop curses from drawing while the PNG owns the framebuffer. The
        # renderer reads the actual framebuffer geometry and pixel bitfields.
        curses.def_prog_mode()
        curses.endwin()
        _reset_terminal()
        info = (pitv_framebuffer.display_prepared_frame(prepared, "/dev/fb0")
                if prepared is not None else pitv_framebuffer.display_png(image_path, "/dev/fb0"))
        log(
            "Imposter QR PNG written directly to framebuffer: "
            f"{info['width']}x{info['height']} at {info['bits_per_pixel']} bpp, "
            f"stride={info['stride']} bytes; page_flip={info.get('page_flip', False)}."
        )
        # True is a sentinel indicating that the framebuffer contains the PNG;
        # unlike fbi, no child process must remain alive to keep it visible.
        return True
    except Exception as e:
        log(f"Imposter direct framebuffer rendering failed: {type(e).__name__}: {e}")
        try:
            curses.reset_prog_mode()
            curses.curs_set(0)
        except curses.error:
            pass
        return None


def _imposter_stop_join_image(stdscr, displayed, restore_terminal=True):
    """Remove the full-screen PNG; optionally avoid a curses repaint before V2 draws."""
    if displayed is not None:
        try:
            pitv_framebuffer.clear_framebuffer("/dev/fb0")
        except Exception as e:
            log(f"Could not clear QR framebuffer before restoring menu: {type(e).__name__}: {e}")
    try:
        curses.reset_prog_mode()
        curses.curs_set(0)
        stdscr.clear()
        stdscr.clearok(True)
        if restore_terminal:
            stdscr.refresh()
    except curses.error:
        pass


def _imposter_center(stdscr,y,text,attr=0):
    h,w=stdscr.getmaxyx()
    if y<0 or y>=h: return
    text=str(text)
    if len(text)>w-2: text=text[:max(0,w-5)]+"…"
    try: stdscr.addstr(y,max(0,(w-len(text))//2),text,attr)
    except curses.error: pass


def _imposter_draw_lines(stdscr,title,lines):
    h,w=stdscr.getmaxyx()
    stdscr.erase();_imposter_center(stdscr,1,title,curses.color_pair(5)|curses.A_BOLD)
    footer = ("Back: previous player" if
              title.startswith("IMPOSTER — ROUND ") or title.startswith("ROUND ")
              or title == "VOTE NOW" else "Back: end game")
    y=max(3,(h-len(lines))//2)
    for i,item in enumerate(lines[:h-4]):
        text,attr=item if isinstance(item,tuple) else (item,curses.color_pair(3))
        _imposter_center(stdscr,y+i,text,attr)
    _imposter_center(stdscr,h-1,footer,curses.color_pair(3)|curses.A_DIM)
    stdscr.refresh()




_IMPOSTER_DRAW_SCREEN = None

def _imposter_render_screen(state, fallback_title="IMPOSTER", fallback_lines=None):
    """Render Imposter with V2 only when UI_VERSION is 2; never fall back to curses."""
    if UI_VERSION == "2":
        if not _ensure_v2_renderer():
            _wait_for_v2_renderer()
            return True
        try:
            pitv_tvui.render(state, log_fn=log)
            _mark_v2_render_success()
        except Exception as exc:
            _handle_v2_render_error(exc)
        # The phase/input state machine continues, but the display stays blank
        # until the real image renderer succeeds; no text is drawn over it.
        return True
    if _IMPOSTER_DRAW_SCREEN is not None:
        _imposter_draw_lines(
            _IMPOSTER_DRAW_SCREEN, fallback_title,
            fallback_lines or ["Imposter screen unavailable."]
        )
    return False


def _imposter_draw_results(stdscr,results,progress):
    h,w=stdscr.getmaxyx()
    stdscr.erase();_imposter_center(stdscr,0,"VOTE RESULTS",curses.color_pair(5)|curses.A_BOLD)
    ordered=list(results or [])
    max_count=max((int(x.get("count",0)) for x in ordered),default=1)
    max_bar=max(1,min(22,w//3)); y=2
    for item in ordered:
        if y>=h-5:break
        name,count=str(item.get("name",""))[:12],max(0,int(item.get("count",0)))
        n=min(max_bar,int(round(max_bar*count/max(1,max_count)*min(1.0,max(0.0,progress)))))
        try:
            stdscr.addstr(y,1,f"{name:<12}"[:w-2],curses.color_pair(3))
            bx=min(w-2,14)
            if n:stdscr.addstr(y,bx,"█"*min(n,w-bx-2),curses.color_pair(2)|curses.A_BOLD)
            label=f" {count} vote{'s' if count!=1 else ''}"
            cx=max(0,min(w-len(label)-1,bx+n+1));stdscr.addstr(y,cx,label,curses.color_pair(4))
        except curses.error:pass
        y+=1
    top3=sorted(ordered,key=lambda x:(-int(x.get("count",0)),str(x.get("name","")).casefold()))[:3]
    if top3 and h>=13:
        base=h-3;centres=[w//2-15,w//2,w//2+15]
        for i,item in enumerate(reversed(top3)):
            x=max(0,min(w-12,centres[i]-5));height=int((i+2)*min(1.0,max(0.0,progress)))
            try:
                for j in range(height):
                    yy=base-1-j
                    if yy>=0:stdscr.addstr(yy,x,"████",curses.color_pair(7))
                name=str(item.get("name",""))[:10]
                stdscr.addstr(base,x,name.center(min(12,w-x-1))[:w-x-1],curses.color_pair(5)|curses.A_BOLD)
            except curses.error:pass
    _imposter_center(stdscr,h-1,"Actual imposter revealed in 5 seconds",curses.color_pair(3)|curses.A_DIM)
    stdscr.refresh()


def run_imposter(stdscr,players: list[str]) -> None:
    global controller_mode, _imposter_preparation, _IMPOSTER_DRAW_SCREEN
    global _IMPOSTER_RUNNING
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        pitv_tvui.suspend_carousel()
    _IMPOSTER_DRAW_SCREEN = stdscr
    prep_item = None
    with _imposter_preparation_lock:
        if _imposter_preparation and _imposter_preparation.get("total") == len(players):
            prep_item = _imposter_preparation
    if prep_item is not None:
        prep_thread = prep_item.get("thread")
        if prep_thread is not None:
            prep_thread.join()
        with _imposter_preparation_lock:
            if _imposter_preparation is prep_item:
                _imposter_preparation = None
        game_id = prep_item["game_id"]
        url = prep_item["url"]
        prepared_join_path = prep_item.get("image_path")
        prepared_join_frame = prep_item.get("prepared")
        if prep_item.get("error"):
            log(f"Imposter QR pre-render reported: {prep_item['error']}")
    else:
        game_id=secrets.token_urlsafe(9)
        url=f"http://{_imposter_local_ip()}:8080/imposter/join?g={game_id}"
        prepared_join_path = None
        prepared_join_frame = None
    try:pitv_imposter.create_game(game_id,players,url)
    except ValueError as e:
        show_message(stdscr,["IMPOSTER",str(e)],color_pair=1,duration=3.0);return
    prior=controller_mode;controller_mode="GAME_INTERNAL";input_queue.clear()
    choice=0;drawn=None;last_draw=0.0;results_started=None
    join_viewer=None
    join_image_joined=None
    join_attempted_count=None
    log(f"Imposter started with {len(players)} players")
    _IMPOSTER_RUNNING=True
    try:
        while True:
            paused=_announcement_checkpoint()
            if results_started is not None:results_started+=paused
            now=time.time();pitv_imposter.advance_deadlines(game_id,now)
            state=pitv_imposter.read_state()
            if state.get("game_id")!=game_id or state.get("phase")=="ended":break
            phase=str(state.get("phase","join"))
            if phase=="results" and results_started is None:results_started=now
            if phase!="results":results_started=None
            while input_queue:
                cmd=input_queue.pop(0)
                if isinstance(cmd,tuple):continue
                if cmd == "HOME":
                    pitv_imposter.end_game(game_id)
                    return
                if cmd == "BACK" and phase in ("round", "round_complete", "vote"):
                    result = pitv_imposter.rewind_turn(game_id)
                    if result.get("ok"):
                        choice = 0
                        log(f"Imposter turn rewound to {result.get('current_turn', '?')}")
                    else:
                        log("Imposter Back ignored: no earlier player in this round.")
                    # Re-read state before handling any more queued keys, because
                    # Back can move the game from round_complete or vote back into round.
                    break
                if cmd == "BACK":
                    pitv_imposter.end_game(game_id)
                    return
                if phase=="round" and cmd in ("SELECT","RIGHT"):
                    pitv_imposter.advance_turn(game_id)
                elif phase=="round_complete":
                    if cmd in ("UP","DOWN","LEFT","RIGHT"):
                        choice=1-choice
                    elif cmd=="SELECT":
                        if choice==0:
                            if not pitv_imposter.repeat_round(game_id):
                                log("Imposter: could not start another clue round.")
                            choice=0
                        else:
                            pitv_imposter.start_vote(game_id)
                elif phase=="revealed" and cmd=="SELECT":
                    pitv_imposter.next_round(game_id);choice=0
            pitv_imposter.advance_deadlines(game_id)
            state=pitv_imposter.read_state();phase=str(state.get("phase","join"));now=time.time()
            if phase!="join" and join_viewer is not None:
                _imposter_stop_join_image(stdscr,join_viewer,restore_terminal=False)
                join_viewer=None
                join_image_joined=None
                join_attempted_count=None
                drawn=None
                last_draw=0.0
            joined_count=sum(1 for p in state.get("players",[]) if p.get("joined"))
            join_needs_refresh=(phase=="join" and (
                (join_viewer is None and join_attempted_count!=joined_count)
                or (join_viewer is not None and joined_count!=join_image_joined)
            ))
            due=now-last_draw >= (0.30 if phase in ("vote","results") else 0.45)
            sig=(phase,state.get("joined_count"),state.get("round_number"),state.get("turn_index"),choice,
                 tuple((x.get("name"),x.get("count")) for x in state.get("results",[])))
            if join_needs_refresh or (due and (sig!=drawn or phase in ("vote","results"))):
                if phase=="join":
                    if join_needs_refresh:
                        if (join_viewer is None and joined_count == 0
                                and prepared_join_path and prepared_join_frame is not None):
                            # QR generation and the expensive pixel conversion finished
                            # while player PINs were being entered. Showing it now is
                            # just a prepared-buffer write/page flip.
                            image_path = prepared_join_path
                            join_attempted_count = joined_count
                            join_viewer = _imposter_start_join_image(
                                stdscr, image_path, prepared_join_frame)
                            prepared_join_frame = None
                            if join_viewer is not None:
                                join_image_joined = joined_count
                            else:
                                _imposter_render_screen({"view": "IMPOSTER_ERROR",
                                    "error_title": "JOIN QR DISPLAY ERROR",
                                    "error_message": "The prepared QR image could not be displayed.",
                                    "join_url": url}, "JOIN QR DISPLAY ERROR",
                                    ["The prepared QR image could not be displayed.", url])
                        else:
                            if join_viewer is not None:
                                image_path = _imposter_update_join_count(joined_count, len(players))
                                if not image_path:
                                    image_path = _imposter_render_join_image(url, joined_count, len(players))
                            else:
                                image_path = _imposter_render_join_image(url, joined_count, len(players))
                            join_attempted_count=joined_count
                            if image_path and join_viewer is not None:
                                # Re-render the count text, then update only that narrow
                                # band. The framebuffer helper uses page-flipping where
                                # supported so the number changes as a snap, not a wipe.
                                try:
                                    info=pitv_framebuffer.display_png_region(
                                        image_path, "/dev/fb0", (0, 615, 1280, 654))
                                    join_image_joined=joined_count
                                    log(
                                        "Imposter player count updated without redrawing QR: "
                                        f"{joined_count}/{len(players)}; "
                                        f"band={info['width']}x{info['height']}; "
                                        f"page_flip={info.get('page_flip', False)}."
                                    )
                                except Exception as e:
                                    join_image_joined=joined_count
                                    log(
                                        "Imposter player-count framebuffer update failed: "
                                        f"{type(e).__name__}: {e}. Keeping the existing QR on screen."
                                    )
                            elif image_path:
                                join_viewer=_imposter_start_join_image(stdscr,image_path)
                                if join_viewer is not None:
                                    join_image_joined=joined_count
                                else:
                                    _imposter_render_screen({"view": "IMPOSTER_ERROR",
                                        "error_title": "JOIN QR DISPLAY ERROR",
                                        "error_message": "The generated QR image could not be displayed.",
                                        "join_url": url}, "JOIN QR DISPLAY ERROR",
                                        ["The generated QR image could not be displayed.", url])
                            elif join_viewer is None:
                                _imposter_render_screen({"view": "IMPOSTER_ERROR",
                                    "error_title": "QR IMAGE GENERATION ERROR",
                                    "error_message": "PiTV could not create a real QR image.",
                                    "join_url": url}, "QR IMAGE GENERATION ERROR",
                                    ["PiTV could not create a QR image.", url])
                elif phase in ("choose_category", "choose_word"):
                    selection_stage = "category" if phase == "choose_category" else "word"
                    _imposter_render_screen({
                        "view": "IMPOSTER_WORD",
                        "selection_stage": selection_stage,
                        "word_picker": state.get("word_picker", ""),
                        "players": [p.get("name", "") for p in state.get("players", [])],
                        "round_number": int(state.get("round_number", 1) or 1),
                    }, "IMPOSTER", [
                        "All players are connected.",
                        "The word chooser is selecting a category." if phase == "choose_category"
                        else "The word chooser is selecting a word from that category.",
                        "The imposter receives only the category, never the word.",
                    ])
                elif phase=="round":
                    names=[str(p.get("name", "")) for p in state.get("players",[])]
                    idx=max(0,min(int(state.get("turn_index",0) or 0),max(0,len(names)-1)))
                    who=names[idx] if names else "?"
                    _imposter_render_screen({
                        "view": "IMPOSTER_TURN",
                        "round_number": int(state.get("round_number", 1) or 1),
                        "turn_index": idx,
                        "current_turn": who,
                        "players": names,
                        "player_count": len(names),
                    }, f"IMPOSTER — ROUND {state.get('round_number', 1)}", [
                        f"NOW IT IS {who.upper()}'S GO",
                        "Give a clue without saying the exact word.",
                        "Select: next player",
                    ])
                elif phase=="round_complete":
                    _imposter_render_screen({
                        "view": "IMPOSTER_ROUND_COMPLETE",
                        "round_number": int(state.get("round_number", 1) or 1),
                        "choice": choice,
                        "players": [p.get("name", "") for p in state.get("players", [])],
                    }, "ROUND COMPLETE", [
                        "Everyone has had a turn.",
                        "Another clue round or start the vote.",
                        "Up/Down: choose; Select: confirm",
                    ])
                elif phase=="vote":
                    rem=max(0,int(float(state.get("vote_ends_at",now))-now+0.999))
                    _imposter_render_screen({
                        "view": "IMPOSTER_VOTE",
                        "seconds_remaining": rem,
                        "player_count": len(state.get("players", [])),
                        "votes_cast": len(state.get("votes", {})),
                    }, "VOTE NOW", [
                        f"{rem} seconds remaining.",
                        "Choose who you think the imposter is on your phone.",
                    ])
                elif phase=="results":
                    elapsed=max(0.0, now-float(results_started or now))
                    if elapsed < 1.0:
                        podium_stage = 0
                    elif elapsed < 3.0:
                        podium_stage = 1
                    elif elapsed < 5.0:
                        podium_stage = 2
                    else:
                        podium_stage = 3
                    _imposter_render_screen({
                        "view": "IMPOSTER_RESULTS",
                        "results": state.get("results", []),
                        "podium_stage": podium_stage,
                    }, "VOTE RESULTS", ["The votes are being revealed."])
                elif phase=="revealed":
                    _imposter_render_screen({
                        "view": "IMPOSTER_REVEALED",
                        "imposter": state.get("imposter", "?"),
                        "category": state.get("category", ""),
                        "word": state.get("word", ""),
                        "results": state.get("results", []),
                    }, "REVEAL", [
                        "THE IMPOSTER WAS: " + str(state.get("imposter", "?")).upper(),
                        "THE CATEGORY WAS: " + str(state.get("category", "")),
                        "THE WORD WAS: " + str(state.get("word", "")),
                        "Select: new roles and word; Back: exit",
                    ])
                drawn=sig;last_draw=time.time()
            time.sleep(0.08)
    finally:
        if join_viewer is not None:
            _imposter_stop_join_image(stdscr,join_viewer,restore_terminal=False)
        _IMPOSTER_RUNNING=False
        pitv_imposter.end_game(game_id);input_queue.clear();controller_mode=prior
        _IMPOSTER_DRAW_SCREEN = None
        if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
            try:
                pitv_tvui.reset_cache()
            except Exception:
                pass


def route_remote_key(tok: str) -> None:
    """One place that decides where a remote or portal nav key goes.

    Order matters: a running game wins (it's on the PiTV input and its keys are
    injected for real), then Sky if Sky is what's on screen, then the menu.
    HOME is always the way back to PiTV — if Sky was driving, it also flips the
    TV to the Pi's input, so you're never left pressing keys at a menu you
    can't see."""
    global fake_off_active
    tok = tok.upper()
    if _announcer.active:
        if tok in ("BACK", "HOME", "SELECT", "ENTER"):
            _announcer.dismiss()
        return
    if fake_off_active:
        # Back/Home wakes the simulated screen. All other keys are ignored
        # while the display is intentionally blank. Also stop any game still
        # unwinding from the command that blanked the screen.
        if tok in ("BACK", "HOME"):
            fake_off_active = False
            input_queue.clear()
            input_queue.append("HOME")
        return
    if tok == "HOME":
        if _sky_routes_keys():
            _run_cec_cmd("tx 1f:82:20:00")     # back to PiTV (HDMI 2)
        input_queue.append("HOME")
        return
    if tok == "BACK" and controller_mode == "GAME_EXTERNAL":
        # Back is an exit command in PiTV's external-game runner, not an
        # in-game key. Keep it working even while browser text input is leased.
        input_queue.append("BACK")
        return
    if controller_mode == "GAME_EXTERNAL" and _web_keyboard_claim_active():
        # There is no way to identify which human pressed the HomeKit RemoteKey.
        # While a browser owns text entry, discard competing remote navigation;
        # the lease owner's typed text and fixed TYPE_KEY commands bypass this.
        log(f"Remote key {tok} ignored while the phone keyboard owns game input")
        return
    if controller_mode == "GAME_EXTERNAL":
        # ENTER behaves as SELECT here (Enter AND Space), so a remote's Enter
        # still starts games whose prompt is "press SPACE to play".
        _remote_inject("SELECT" if tok == "ENTER" else tok)
        return
    if _sky_routes_keys() and sky_key(tok):
        return
    q = "SPEED" if tok == "PLAY" else "SELECT" if tok == "ENTER" else tok
    if q in REMOTE_MENU_NAV:
        input_queue.append(q)


# ─────────────────────────────────────────────────────────────────────
# GUEST PAIRING CODE  (proof of presence)
# ─────────────────────────────────────────────────────────────────────
#
# The second half of a guest sign-in. After their account password the portal
# asks for a "connection password" — a 6-digit code shown ON THE TV — so you
# have to be able to see the screen to finish signing in. That is exactly what
# someone who has merely VPN'd onto the network cannot do. It rotates every few
# minutes, so a photo of the telly goes stale.
#
# It is never on screen unless asked for, and it only works while Guest Mode is
# on: switch Guest Mode off and the code stops being shown and stops being
# accepted. tv_menu owns it because it owns the screen; guest-portal.py reads
# the same file to check it.
PAIR_FILE       = "PAIRING"
GUEST_MODE_FILE = "/tmp/pitv-guest-mode"
PAIR_ROTATE     = 300      # a code is good for 5 minutes
PAIR_SHOW_SECS  = 30       # how long "show it on the TV" stays up
PAIR_SHOW_COOL  = 20       # ignore repeat requests inside this
_pair_restore   = None     # input to switch back to after showing the code


_pair_cache = (0.0, {})

# A PIN revealed from the admin portal is an ephemeral overlay, separate from
# the guest connection password. The screen loop owns drawing; the FIFO thread
# only updates this small, locked record.
PIN_SHOW_SECS = 5
_pin_display_lock = threading.Lock()
_pin_display_state = {"name": "", "pin": "", "until": 0.0}


def _pair_load() -> dict:
    """Cached for a second: the render loop asks ~12 times a second and we are
    the only writer, so re-reading the file every frame is pure waste on a Zero
    2 W."""
    global _pair_cache
    now = time.time()
    if now - _pair_cache[0] < 1.0:
        return dict(_pair_cache[1])
    try:
        d = pitv_state.load_section("PAIRING", {})
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    _pair_cache = (now, d)
    return dict(d)


def _pair_save(d: dict) -> None:
    global _pair_cache
    try:
        pitv_state.save_section("PAIRING", d)
    except Exception as exc:
        log(f"Could not save central pairing state: {exc}")
    _pair_cache = (time.time(), dict(d))


def pair_enabled() -> bool:
    """Tied to Guest Mode — there is no separate switch. Guest Mode off means
    the code is neither shown nor accepted."""
    try:
        with open(GUEST_MODE_FILE) as f:
            return f.read().strip().lower() == "on"
    except OSError:
        return False


def pair_clear() -> None:
    """Drop the live code and take it off screen (Guest Mode going off)."""
    d = _pair_load()
    if d.get("code") or d.get("show_until"):
        d.pop("code", None)
        d["show_until"] = 0
        _pair_save(d)


def pair_code() -> str:
    """The current code, rotating it when it expires. `secrets`, not `random`:
    it is a credential, however short-lived."""
    if not pair_enabled():
        return ""
    d = _pair_load()
    now = time.time()
    if not d.get("code") or d.get("expires", 0) < now:
        d["code"]    = f"{secrets.randbelow(1000000):06d}"
        d["expires"] = now + PAIR_ROTATE
        _pair_save(d)
    return d["code"]


def player_pin_showing() -> bool:
    with _pin_display_lock:
        return float(_pin_display_state.get("until", 0)) > time.time()


def show_player_pin(pin: str, name: str) -> bool:
    """Show a validated six-digit player PIN on the TV for five seconds."""
    global _pair_restore
    pin = str(pin).strip()
    name = " ".join(str(name).split())[:40]
    if len(pin) != 6 or not pin.isdigit() or not name:
        log("Rejected invalid player PIN display request")
        return False

    with _pin_display_lock:
        _pin_display_state.update({
            "name": name,
            "pin": pin,
            "until": time.time() + PIN_SHOW_SECS,
        })

    # If the TV is on another known input, temporarily switch to PiTV and
    # use the existing restoration mechanism so the previous input returns.
    # As with the pairing overlay, do not interrupt an external game.
    if (controller_mode != "GAME_EXTERNAL"
            and tv_input_phys not in (None, PITV_INPUT_PHYS)):
        if _pair_restore is None:
            _pair_restore = tv_input_phys
        _run_cec_cmd(f"tx 1f:82:{PITV_INPUT_PHYS}")
    log(f"Player PIN display requested for {name} ({PIN_SHOW_SECS}s)")
    return True


def draw_player_pin_overlay(stdscr) -> None:
    """Draw a large, high-contrast player PIN overlay for five seconds."""
    with _pin_display_lock:
        display = dict(_pin_display_state)
    left = float(display.get("until", 0)) - time.time()
    if left <= 0:
        return

    max_y, max_x = stdscr.getmaxyx()
    if max_y < 4 or max_x < 8:
        return
    lines = [
        "PLAYER PIN",
        str(display.get("name", "")),
        "",
        "  ".join(str(display.get("pin", ""))),
        "",
        f"Disappears in {max(1, int(left + 0.999))}s",
    ]
    lines = [line[:max_x - 2] for line in lines]
    width = min(max_x - 2, max(len(line) for line in lines) + 8)
    width = max(1, width)
    top = max(0, (max_y - len(lines) - 2) // 2)
    x0 = max(0, (max_x - width) // 2)
    for row in range(len(lines) + 2):
        try:
            stdscr.addstr(top + row - 1, x0, " " * width, curses.A_REVERSE)
        except curses.error:
            pass
    for row, line in enumerate(lines):
        attr = curses.A_REVERSE | (curses.A_BOLD if row in (0, 3) else curses.A_DIM)
        try:
            stdscr.addstr(top + row, max(0, (max_x - len(line)) // 2), line, attr)
        except curses.error:
            pass


def pair_showing() -> bool:
    return _pair_load().get("show_until", 0) > time.time()


def pair_show():
    """Put the code up big for half a minute, as the portal's 'show me the
    connection password' button asks. If the TV is on another input (watching
    Sky), flip to the Pi for those seconds and then put it back — the guest
    presses the button, looks up, and Sky returns on its own."""
    global _pair_restore
    if not pair_enabled():
        return False
    d = _pair_load()
    now = time.time()
    if d.get("show_until", 0) > now - PAIR_SHOW_COOL:
        return True                      # already up (or only just down)
    pair_code()                          # make sure one exists
    d = _pair_load()
    d["show_until"] = now + PAIR_SHOW_SECS
    _pair_save(d)
    # Don't yank the input out from under a running game — and during one the
    # menu isn't drawing anyway, so there would be nothing to show.
    if controller_mode != "GAME_EXTERNAL" and tv_input_phys not in (None, PITV_INPUT_PHYS):
        _pair_restore = tv_input_phys
        _run_cec_cmd(f"tx 1f:82:{PITV_INPUT_PHYS}")
        log(f"Pairing code shown — input {tv_input_phys} -> PiTV, back after "
            f"{PAIR_SHOW_SECS}s")
    else:
        log("Pairing code shown on the TV")
    return True


def pair_restore_input():
    """Called from the render loop once the code comes down."""
    global _pair_restore
    if _pair_restore and not pair_showing():
        back, _pair_restore = _pair_restore, None
        _run_cec_cmd(f"tx 1f:82:{back}")
        log(f"Pairing code hidden — input back to {back}")


def sky_power(on: bool) -> bool:
    """Sky Q's own standby, separate from the TV's."""
    d = _load_sky()
    if not d.get("enabled"):
        return False
    la = int(d.get("logical", SKY_DEFAULT_LA)) & 0xF
    _run_cec_cmd(f"{'on' if on else 'standby'} {la}")
    log(f"Sky: power {'on' if on else 'standby'} (device {la})")
    return True


def _run_cec_cmd(cmd_str):
    """Run cec-cmd.sh with its (chatty) output suppressed.

    cec-client prints 'opening a connection to the CEC adapter…' to stdout;
    if that inherited the menu tty it scribbled over the UI. Discarding it
    keeps the screen clean.
    """
    def _run():
        try:
            subprocess.run(["/opt/pitv/cec-cmd.sh", cmd_str],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15)
        except Exception as e:
            log(f"cec-cmd.sh {cmd_str!r} error: {e}")
    threading.Thread(target=_run, daemon=True).start()


_kill_stop   = threading.Event()
_kill_thread = None


def _set_kill_switch(on):
    """HomeKit 'kill switch'. While on, repeatedly send CEC standby so the TV
    can't stay powered on; turning it off stops that. Re-sends every 15 s so a
    TV that gets switched on is forced back off within a few seconds."""
    global _kill_thread
    if on:
        if _kill_thread and _kill_thread.is_alive():
            return
        _kill_stop.clear()

        def _loop():
            while not _kill_stop.is_set():
                _run_cec_cmd("standby 0")
                _kill_stop.wait(7)

        _kill_thread = threading.Thread(target=_loop, daemon=True)
        _kill_thread.start()
        log("Kill switch ON — forcing TV to stay off")
    else:
        _kill_stop.set()
        log("Kill switch OFF")


# ── Joke mode ────────────────────────────────────────────────────────
# A prank switch: while it's on, wait a random 10–50 minutes, then quietly
# ask the TV to go to standby, pick a fresh delay and do it again. The TV
# looks like it's dying of its own accord rather than being switched off,
# which is the whole joke. Unlike the kill switch it never re-sends standby,
# so whoever's watching can just turn the TV straight back on.
JOKE_MIN_MINUTES = 10
JOKE_MAX_MINUTES = 50
JOKE_STATE_FILE  = "/tmp/pitv-joke-mode"

_joke_stop   = threading.Event()
_joke_thread = None


def _write_joke_state(on):
    """Publish joke mode so the Homebridge switch (and `screen joke status`)
    can see it — same pattern as /tmp/pitv-guest-mode."""
    try:
        with open(JOKE_STATE_FILE, "w") as f:
            f.write("on" if on else "off")
    except OSError:
        pass


def _set_joke_mode(on):
    """HomeKit 'Joke Mode'. On: loop forever picking a random delay between
    JOKE_MIN_MINUTES and JOKE_MAX_MINUTES and sending one CEC standby when it
    expires. Off: stop; a delay already counting down is abandoned."""
    global _joke_thread
    if on:
        if _joke_thread and _joke_thread.is_alive():
            return
        _joke_stop.clear()
        _write_joke_state(True)

        def _loop():
            while not _joke_stop.is_set():
                mins = random.randint(JOKE_MIN_MINUTES, JOKE_MAX_MINUTES)
                log(f"Joke mode: TV off in {mins} min")
                if _joke_stop.wait(mins * 60):
                    return                     # switched off mid-countdown
                log("Joke mode: TV off")
                _run_cec_cmd("standby 0")      # one nudge, not the kill switch

        _joke_thread = threading.Thread(target=_loop, daemon=True)
        _joke_thread.start()
        log("Joke mode ON")
    else:
        _joke_stop.set()
        _write_joke_state(False)
        log("Joke mode OFF")


_write_joke_state(False)      # never come back from a reboot still pranking


_hardlock_stop = threading.Event()


def _save_lock_state():
    """Persist the lockout to disk.

    A lockdown that a power cycle clears isn't a lockdown — before this, pulling
    the plug reset `hard_locked` to False and the Pi came back to a usable menu.
    Now the state is written whenever it changes and restored at startup."""
    try:
        pitv_state.save_section("LOCK_STATE",
                                {"hard": hard_locked, "locked": system_locked})
    except Exception as exc:
        log(f"Could not save central lock state: {exc}")


def _restore_lock_state():
    """Called once at startup: come back up in whatever lock state we left in."""
    global system_locked, current_view
    try:
        st = pitv_state.load_section("LOCK_STATE", {})
        if not isinstance(st, dict):
            return
    except Exception:
        return
    if st.get("hard"):
        log("Lockdown restored after restart — still locked down")
        _start_hardlock()
        current_view = "HARDLOCK"
    elif st.get("locked"):
        system_locked = True
        current_view  = "LOCKED"
        log("Lockout restored after restart")


def _start_hardlock():
    """Escalated lockdown (emergency code failed 3x): force the TV off every
    7 s and block the screen. Only `screen unlock authorise <code>` clears it."""
    global hard_locked
    if hard_locked:
        return
    hard_locked = True
    _hardlock_stop.clear()

    def _loop():
        # 15 s grace before enforcement kicks in (if authorised in time,
        # the TV is never touched).
        if _hardlock_stop.wait(15):
            return
        while not _hardlock_stop.is_set():
            _run_cec_cmd("standby 0")          # kill switch: force TV off
            _hardlock_stop.wait(7)
    threading.Thread(target=_loop, daemon=True).start()
    _save_lock_state()
    log("HARD LOCK engaged — screen blocked; TV forced off in 15s (then every 7s)")


def _clear_hardlock():
    """`screen unlock authorise <code>`: end the lockdown — kill switch off,
    TV on, input -> PiTV, back to the menu."""
    global hard_locked, system_locked, otp_fail_count, lock_fail_count
    global lock_entered, lock_error, current_view
    _hardlock_stop.set()
    _set_kill_switch(False)
    hard_locked    = False
    system_locked  = False
    otp_fail_count = lock_fail_count = 0
    lock_entered   = lock_error = ""
    _save_lock_state()
    _run_cec_cmd("on 0")
    _run_cec_cmd("tx 1f:82:20:00")             # switch to PiTV (HDMI 2)
    current_view = "MENU"
    log("Authorised — hard lock cleared, TV on, input PiTV")


_restore_lock_state()


_remote_ui       = None
_remote_ui_tried = False
_current_game    = None      # binary of the running external game (per-game keys)


def _remote_keymap():
    # Each token maps to one or more keycodes. SELECT and PLAY both send
    # Enter + Space so either the tap or play/pause confirms a menu AND fires /
    # starts (e.g. Space Invaders' "press SPACE to play").
    if not EVDEV_OK:
        return {}
    return {
        "UP":     [ecodes.KEY_UP],    "DOWN":  [ecodes.KEY_DOWN],
        "LEFT":   [ecodes.KEY_LEFT],  "RIGHT": [ecodes.KEY_RIGHT],
        "SELECT": [ecodes.KEY_ENTER, ecodes.KEY_SPACE],
        "PLAY":   [ecodes.KEY_ENTER, ecodes.KEY_SPACE],
        "ENTER":  [ecodes.KEY_ENTER], "SPACE": [ecodes.KEY_SPACE],
        "TAB":    [ecodes.KEY_TAB],   "ESC":   [ecodes.KEY_ESC],
        "BKSP":   [ecodes.KEY_BACKSPACE],
        "BACK":   [ecodes.KEY_ESC],   "SPEED": [ecodes.KEY_R],
    }


# Punctuation → (keycode, needs-shift). Letters/digits are derived directly.
def _punct_map():
    if not EVDEV_OK:
        return {}
    e = ecodes
    return {
        ' ': (e.KEY_SPACE, False),
        '-': (e.KEY_MINUS, False), '_': (e.KEY_MINUS, True),
        '=': (e.KEY_EQUAL, False), '+': (e.KEY_EQUAL, True),
        '.': (e.KEY_DOT, False),   '>': (e.KEY_DOT, True),
        ',': (e.KEY_COMMA, False), '<': (e.KEY_COMMA, True),
        '/': (e.KEY_SLASH, False), '?': (e.KEY_SLASH, True),
        ';': (e.KEY_SEMICOLON, False), ':': (e.KEY_SEMICOLON, True),
        "'": (e.KEY_APOSTROPHE, False), '"': (e.KEY_APOSTROPHE, True),
        '[': (e.KEY_LEFTBRACE, False),  '{': (e.KEY_LEFTBRACE, True),
        ']': (e.KEY_RIGHTBRACE, False), '}': (e.KEY_RIGHTBRACE, True),
        '\\': (e.KEY_BACKSLASH, False), '|': (e.KEY_BACKSLASH, True),
        '`': (e.KEY_GRAVE, False),  '~': (e.KEY_GRAVE, True),
        '!': (e.KEY_1, True), '@': (e.KEY_2, True), '#': (e.KEY_3, True),
        '$': (e.KEY_4, True), '%': (e.KEY_5, True), '^': (e.KEY_6, True),
        '&': (e.KEY_7, True), '*': (e.KEY_8, True), '(': (e.KEY_9, True),
        ')': (e.KEY_0, True),
    }


def _char_to_key(ch):
    """Map a single character to (keycode, needs_shift), or None."""
    if not ch or not EVDEV_OK:
        return None
    if ch.isalpha() and ch.isascii():
        return (getattr(ecodes, f"KEY_{ch.upper()}", None), ch.isupper())
    if ch.isdigit():
        return (getattr(ecodes, f"KEY_{ch}", None), False)
    return _punct_map().get(ch)


def _all_inject_keys():
    ks = {k for v in _remote_keymap().values() for k in v}
    ks |= {ecodes.KEY_SPACE, ecodes.KEY_LEFTSHIFT, ecodes.KEY_ENTER,
           ecodes.KEY_BACKSPACE, ecodes.KEY_TAB, ecodes.KEY_ESC}
    for c in "abcdefghijklmnopqrstuvwxyz0123456789":
        kc = _char_to_key(c)
        if kc and kc[0] is not None:
            ks.add(kc[0])
    for kc, _sh in _punct_map().values():
        ks.add(kc)
    return sorted(ks)


def _ensure_remote_ui():
    """Lazily open the shared uinput device used to type into EXTERNAL games
    (the Apple remote and the SSH `screen remote`). No-ops if not permitted."""
    global _remote_ui, _remote_ui_tried
    if not EVDEV_OK:
        return None
    if _remote_ui is None and not _remote_ui_tried:
        _remote_ui_tried = True
        try:
            _remote_ui = UInput({ecodes.EV_KEY: _all_inject_keys()},
                                name="pitv-remote-kb")
        except Exception as e:
            log(f"Remote uinput unavailable: {e}")
    return _remote_ui


def _press_keys(keycodes, shift=False):
    if _announcer.active:
        return                            # the game is paused
    ui = _ensure_remote_ui()
    if not ui:
        return
    try:
        if shift:
            ui.write(ecodes.EV_KEY, ecodes.KEY_LEFTSHIFT, 1); ui.syn()
        for kc in keycodes:
            if kc is None:
                continue
            ui.write(ecodes.EV_KEY, kc, 1); ui.syn()
            time.sleep(0.02)
            ui.write(ecodes.EV_KEY, kc, 0); ui.syn()
        if shift:
            ui.write(ecodes.EV_KEY, ecodes.KEY_LEFTSHIFT, 0); ui.syn()
    except Exception as e:
        log(f"Remote inject error: {e}")


def _remote_inject(token):
    """Inject keystrokes so a remote (Apple Home / SSH `screen remote`) can
    drive EXTERNAL games, which read the console keyboard, not input_queue."""
    keys = _remote_keymap().get(token)
    if keys:
        _press_keys(keys)


def _inject_char(ch):
    """Type one literal character into a running EXTERNAL game (e.g. a digit
    for Sudoku, or 'f' to flag in Minesweeper) over `screen remote`."""
    mapped = _char_to_key(ch)
    if mapped and mapped[0] is not None:
        _press_keys([mapped[0]], shift=mapped[1])


_udp_reject_count = 0
_udp_reject_logged = 0.0


def listen_cec_udp():
    """Authenticated control channel from homebridge-pitv-tv over localhost UDP.

    EVERY datagram must be signed: "PITV1 <ts> <nonce> <hmac> <payload>", keyed
    on the shared control key (see pitv_secrets.py). Unsigned, stale, replayed
    or wrongly-keyed datagrams are counted and dropped. Before this, anything
    that could reach the socket could switch the TV on, arm the kill switch or
    open the guest portal.

    Homebridge is sandboxed and can't write our /tmp FIFO, but it can always
    send a localhost datagram. Accepted payloads:
      TV_ON / TV_OFF     -> CEC power on / standby (this process owns the bus)
      KILL_ON / KILL_OFF -> kill switch (keep the TV forced off)
      JOKE_ON / JOKE_OFF -> joke mode (TV "dies" after a random 10-50 min)
      CEC tx <frame>     -> raw CEC frame, e.g. input switching (whitelisted)
      KEY <TOKEN>        -> Apple Home / Control Centre remote. Routed by
                            route_remote_key(): a running game, the Sky box, or
                            the PiTV menu. Tokens: UP/DOWN/LEFT/RIGHT/SELECT/
                            PLAY/BACK/HOME/SPEED.
      SKY <TOKEN>        -> explicit Sky Q button (portal Sky panel); ignored
                            unless `screen sky on`.
      SKY_POWER_ON/OFF   -> Sky Q's own standby
    """
    import socket
    global _udp_reject_count, _udp_reject_logged
    verifier = pitv_secrets.CommandVerifier()
    if not verifier.key:
        log("CONTROL KEY MISSING — UDP control channel will reject everything. "
            "Run ./deploy.sh (or: screen control status)")
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", CEC_UDP_PORT))
    except Exception as e:
        log(f"Control UDP listener bind failed: {e}")
        return
    log(f"Control UDP listener ready on 127.0.0.1:{CEC_UDP_PORT}")
    while True:
        try:
            data, _ = sock.recvfrom(512)
            if verifier.maybe_reload():
                log("Control key changed — reloaded "
                    f"(fingerprint {pitv_secrets.key_fingerprint(verifier.key)})")
            raw = data.decode("utf-8", "ignore").strip()
            msg, why = verifier.verify(raw)
            if why:
                # Never log the datagram itself — it could be someone else's
                # valid command being replayed at us. Count and summarise.
                _udp_reject_count += 1
                if time.time() - _udp_reject_logged > 30:
                    _udp_reject_logged = time.time()
                    log(f"Control UDP: rejected ({why}); "
                        f"{_udp_reject_count} refused so far")
                continue
            up = msg.upper()
            if up in ("TV_ON", "TV_OFF"):
                log(f"HomeKit CEC: {up}")
                _set_tv_power("on" if up == "TV_ON" else "off")
                _run_cec_cmd("on 0" if up == "TV_ON" else "standby 0")
            elif up in ("KILL_ON", "KILL_OFF"):
                _set_kill_switch(up == "KILL_ON")
            elif up in ("JOKE_ON", "JOKE_OFF"):
                _set_joke_mode(up == "JOKE_ON")
            elif up in ("GUEST_ON", "GUEST_OFF"):
                # Gate the guest web portal (it reads this file). Guest Mode is
                # also the switch for the connection password, so switching it
                # off drops the live code and takes it off screen.
                state = "on" if up == "GUEST_ON" else "off"
                log(f"Guest mode -> {state}")
                try:
                    with open(GUEST_MODE_FILE, "w") as f:
                        f.write(state)
                except OSError:
                    pass
                if state == "off":
                    pair_clear()
                    _clear_web_keyboard_lease(owner_admin=False)
            elif up == "PAIR_SHOW":
                pair_show()
            elif up in ("SKY_POWER_ON", "SKY_POWER_OFF"):
                sky_power(up.endswith("_ON"))
            elif up.startswith("SKY "):
                sky_key(up[4:].strip())                   # no-op while Sky is off
            elif up.startswith("KEY "):
                route_remote_key(up[4:].strip())
            elif msg.startswith("CEC "):
                frame = msg[4:].strip()
                if _CEC_TX_RE.match(frame):
                    log(f"HomeKit CEC frame: {frame}")
                    _run_cec_cmd(frame)
                else:
                    log(f"CEC UDP: rejected {frame!r}")
        except Exception as e:
            log(f"CEC UDP error: {e}")
            time.sleep(0.5)


# ─────────────────────────────────────────────────────────────────────
# ANNOUNCEMENTS  (`screen announce`, or the admin web page)
# ─────────────────────────────────────────────────────────────────────
#
# A message shown over whatever is on the TV. pitv_announce.py runs the
# announcement in its own thread and pitv_overlay.py puts the picture up; this
# part pauses PiTV while that happens:
#
#   * external games and screensavers are frozen (SIGSTOP) and later continued;
#   * the menu and the built-in games stop at _announcement_checkpoint();
#   * AirPlay carries on underneath, because freezing it would drop the phone.

_foreground_lock      = threading.Lock()
_foreground_proc      = None      # the external program on screen, if any
_foreground_pausable  = True
_foreground_frozen    = False     # an announcement is holding programs paused
_foreground_paused: list = []     # the process ids it froze
_IMPOSTER_RUNNING     = False


def _set_foreground_process(proc, pausable: bool = True) -> None:
    """Note which external program owns the screen (None when it ends)."""
    global _foreground_proc, _foreground_pausable
    with _foreground_lock:
        _foreground_proc, _foreground_pausable = proc, pausable
        if proc is not None and pausable and _foreground_frozen:
            # It started just as an announcement went up.
            _foreground_paused.extend(pitv_announce.pause_processes(proc.pid))


def _nudge_home() -> None:
    """Keep the "leave this game" request that ended an announcement early."""
    if "HOME" not in input_queue:
        input_queue.append("HOME")


class _AnnouncementHost:
    """What pitv_announce.Announcer needs from the menu."""

    DISMISS_KEYS = {"BACK", "HOME", "SELECT"}
    IGNORED_KEYS = {"UP", "DOWN", "LEFT", "RIGHT", "SPEED", "ENTER", "PLAY"}

    def __init__(self):
        self._restore_input = None
        self._fake_off = False

    log = staticmethod(log)

    def refusal(self) -> str:
        if tv_power_state == "off":
            return pitv_announce.TV_OFF_MESSAGE
        if tv_power_state != "on":
            return pitv_announce.TV_UNKNOWN_MESSAGE
        if hard_locked:
            return "PiTV is locked down, so nothing was shown."
        return ""

    def begin(self) -> float:
        global _foreground_frozen
        self._fake_off = fake_off_active
        if _IMPOSTER_RUNNING:
            pitv_imposter.pause_deadlines()
        with _foreground_lock:
            _foreground_frozen = True
            if (_foreground_proc is not None and _foreground_pausable
                    and _foreground_proc.poll() is None):
                _foreground_paused.extend(
                    pitv_announce.pause_processes(_foreground_proc.pid))
        # Watching another input: borrow the TV, as the pairing code does.
        if tv_input_phys not in (None, PITV_INPUT_PHYS):
            self._restore_input = tv_input_phys
            _run_cec_cmd(f"tx 1f:82:{PITV_INPUT_PHYS}")
            return 4.0                    # the TV needs a moment to switch
        return 0.0

    def show(self, text: str):
        with _foreground_lock:
            proc, pausable = _foreground_proc, _foreground_pausable
        pids = (pitv_announce.process_tree(proc.pid)
                if proc is not None and proc.poll() is None else [])
        picture = pitv_overlay.show(pitv_overlay.render_announcement(text), pids,
                                    share=bool(pids) and not pausable, log=log)
        log(f"Announcement drawn using the {picture.method}")
        return picture

    def should_stop(self) -> bool:
        return (tv_power_state != "on" or hard_locked or force_home_requested
                or fake_off_active != self._fake_off)

    def dismissed(self) -> bool:
        if self.should_stop():
            return False                  # leave the queue for whoever asked
        waiting = input_queue[:]
        del input_queue[:len(waiting)]
        keep = [item for item in waiting if not isinstance(item, str)
                or item not in self.DISMISS_KEYS | self.IGNORED_KEYS]
        input_queue[:0] = keep            # e.g. a screen asked for by the CLI
        return any(item in self.DISMISS_KEYS for item in waiting
                   if isinstance(item, str))

    def end(self) -> None:
        global _foreground_frozen
        if self.should_stop():
            _nudge_home()
        try:
            # Keys typed on a USB keyboard meanwhile are not for the game.
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
        except (termios.error, OSError, ValueError):
            pass
        with _foreground_lock:
            pitv_announce.resume_processes(_foreground_paused)
            _foreground_paused.clear()
            _foreground_frozen = False
        if _IMPOSTER_RUNNING:
            pitv_imposter.resume_deadlines()
        back, self._restore_input = self._restore_input, None
        # Leave the input alone if someone has changed it since.
        if back and tv_power_state == "on" and tv_input_phys in (back, PITV_INPUT_PHYS):
            _run_cec_cmd(f"tx 1f:82:{back}")


_announcer = pitv_announce.Announcer(_AnnouncementHost())


def _announcement_checkpoint() -> float:
    """Called by every on-screen loop: waits while an announcement is up and
    returns how many seconds that took, so timers can be moved along."""
    return _announcer.wait_until_clear()


def _show_rollback_notice() -> None:
    """After an automatic rollback, say so on the TV the next time it is on."""
    notice = str(pitv_state.read_value("ROLLBACK_NOTICE", "") or "")
    if not notice:
        return
    while tv_power_state != "on" or not _menu_ready_marked or _announcer.active:
        time.sleep(2)
    if _announcer.request({"id": "", "text": notice[:pitv_announce.MAX_CHARS],
                           "seconds": 30, "from": "auto-rollback"}):
        pitv_state.write_value("ROLLBACK_NOTICE", "")


def _handle_announce_command(raw: str) -> None:
    try:
        item = pitv_announce.decode_command(raw)
    except ValueError as exc:
        log(f"Rejected announcement: {exc}")
        return
    _announcer.request(item)


_set_external_game_state(False)  # discard stale state if tv_menu restarted
pitv_announce.mark_active(None)
_clear_web_keyboard_lease()  # leases never survive a menu-service restart
threading.Thread(target=listen_fifo,        daemon=True).start()
threading.Thread(target=listen_cec_remote,  daemon=True).start()
threading.Thread(target=listen_controllers, daemon=True).start()
threading.Thread(target=listen_cec_udp,     daemon=True).start()

log("PiTV started")

if pitv_secrets.is_default_emergency_code():
    log("WARNING: emergency code is still the one published in git — "
        "rotate it with: screen emergency set <6 digits>")


# ─────────────────────────────────────────────────────────────────────
# RENDERER STATE RESET
# ─────────────────────────────────────────────────────────────────────

def reset_renderer_state():
    for fn in (render_starfield, render_matrix):
        for attr in ("stars","grid","cell_char","drops","grid_size"):
            if hasattr(fn, attr):
                delattr(fn, attr)


# ─────────────────────────────────────────────────────────────────────
# SUBPROCESS RUNNERS
# ─────────────────────────────────────────────────────────────────────

def _reset_terminal():
    try:
        subprocess.run(["stty", "sane"], check=False, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _clear_screensaver_background():
    """Clear the full framebuffer before console-based art is drawn.

    The V2 home screen uses a 1280x720 framebuffer image, whereas terminal
    applications can leave a few pixel rows below the Linux console grid.
    Clearing the full device prevents those rows from showing the old menu.
    """
    if UI_VERSION != "2":
        return
    try:
        pitv_framebuffer.clear_framebuffer()
    except Exception as exc:
        log(
            "Could not clear framebuffer before screensaver: "
            f"{type(exc).__name__}: {exc}"
        )


def show_message(stdscr, lines: list, color_pair: int = 4, duration: float = 3.0):
    """Briefly show a centred message block on screen."""
    max_y, max_x = stdscr.getmaxyx()
    stdscr.erase()
    start_y = max(0, (max_y - len(lines)) // 2)
    for i, line in enumerate(lines):
        x = max(0, (max_x - len(line)) // 2)
        try:
            stdscr.addstr(start_y + i, x, line, curses.color_pair(color_pair) | curses.A_BOLD)
        except curses.error:
            pass
    stdscr.refresh()
    time.sleep(duration)


def run_external_art(stdscr, art_entry, duration):
    """
    Launch an external art program. A daemon monitor thread kills it when
    BACK/SELECT/CLEAR/HOME arrives so the exit remains responsive.
    """
    cmd_list, env_extras = art_entry
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        pitv_tvui.suspend_carousel()
    requested_binary = cmd_list[0]
    resolved_binary = resolve_binary(requested_binary)
    if not resolved_binary:
        package = {"cacafire": "caca-utils"}.get(requested_binary, requested_binary)
        log(f"Art program missing: {requested_binary}; install package {package}")
        show_message(stdscr, [
            "ART PROGRAM NOT INSTALLED",
            "",
            f"Binary '{requested_binary}' was not found.",
            f"Install: sudo apt install -y {package}",
        ], color_pair=1, duration=5.0)
        return

    cmd_list = [resolved_binary] + cmd_list[1:]
    env = {**os.environ, **env_extras}
    log(f"Art start: {requested_binary} -> {resolved_binary}")
    curses.def_prog_mode()
    curses.endwin()
    _reset_terminal()
    _clear_screensaver_background()

    try:
        proc = subprocess.Popen(cmd_list, env=env)
    except OSError as e:
        log(f"ERROR starting art {requested_binary}: {type(e).__name__}: {e}")
        curses.reset_prog_mode(); curses.curs_set(0)
        show_message(stdscr, [
            "ART PROGRAM FAILED TO START",
            f"{requested_binary}: {e}",
        ], color_pair=1, duration=4.0)
        return

    _set_foreground_process(proc)
    start      = time.time()
    stop_event = threading.Event()
    intentional_exit = threading.Event()

    def _monitor():
        nonlocal start
        while not stop_event.is_set():
            start += _announcement_checkpoint()
            if duration and (time.time() - start >= duration):
                intentional_exit.set()
                proc.terminate(); return
            if input_queue:
                peek = input_queue[0]
                if peek in ("BACK","SELECT","CLEAR","HOME") or (
                        isinstance(peek, tuple) and peek[0] == "DIRECT_RUN"):
                    intentional_exit.set()
                    proc.terminate(); return
            if proc.poll() is not None:
                return
            time.sleep(0.05)

    monitor = threading.Thread(target=_monitor, daemon=True)
    monitor.start()
    exit_code = proc.wait()
    elapsed = time.time() - start
    stop_event.set()
    monitor.join(timeout=1)
    if proc.poll() is None:
        proc.kill()
    _set_foreground_process(None)

    log(f"Art stop: {requested_binary} (exit={exit_code}, runtime={elapsed:.2f}s)")
    curses.reset_prog_mode(); curses.curs_set(0)
    if exit_code not in (0, -15, -9, 143) and not intentional_exit.is_set():
        show_message(stdscr, [
            "ART PROGRAM EXITED WITH AN ERROR",
            f"{requested_binary} returned status {exit_code}.",
            "Check /tmp/pitv.log for details.",
        ], color_pair=1, duration=4.0)


def _without_setgid(cmd_list: list) -> list:
    """Start a setgid game (Breakout) without its extra group.

    The kernel will not share the display handle of a program that gained
    privileges, so an announcement could not be drawn over it. The group is
    only there for the shared high-score file, which still works because
    deploy.sh puts the PiTV user in that group; if it hasn't, change nothing."""
    try:
        info = os.stat(cmd_list[0])
    except OSError:
        return cmd_list
    setpriv = shutil.which("setpriv") or "/usr/bin/setpriv"
    if (not info.st_mode & stat.S_ISGID or info.st_gid not in os.getgroups()
            or not os.path.exists(setpriv)):
        return cmd_list
    return [setpriv, "--no-new-privs"] + cmd_list


def run_game(stdscr, cmd_list: list):
    """
    Launch a game binary.

    - Checks the binary exists first and shows an error on-screen if not.
    - Only injects SDL env for SDL2 games.
    - Starts the controller-to-keys mapper for ncurses games.
    - Exits on BACK or HOME from the FIFO/controller.
    """
    global controller_mode, _current_game
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        pitv_tvui.suspend_carousel()
    binary = cmd_list[0]

    # ── Pre-flight: is the binary installed? (checks /usr/games too) ──
    resolved = resolve_binary(binary)
    if not resolved:
        pkg_hint = {
            "snake":          "bsdgames",
            "ninvaders":      "ninvaders",
            "lbreakouthd":    "lbreakouthd",
            "chromium-bsu":   "chromium-bsu",
            "vitetris":       "vitetris",
            # added games whose apt package name differs from the binary
            "phear":          "cavezofphear",
            "nethack":        "nethack-console",
            "supertux2":      "supertux",
            # added games where package == binary (listed for a clear message)
            "moon-buggy":     "moon-buggy",
            "opentyrian":     "opentyrian",
            "2048":           "2048",
            "nudoku":         "nudoku",
            "freesweep":      "freesweep",
            "curseofwar":     "curseofwar",
            "crawl":          "crawl",
            "dopewars":       "dopewars",
        }.get(binary, binary)
        msg = [
            "GAME NOT INSTALLED",
            "",
            f"Binary '{binary}' was not found.",
            "Searched: " + "  ".join(_GAME_SEARCH_DIRS),
            "",
            f"Install:  sudo apt install -y {pkg_hint}",
            f"Then check:  ls -l /usr/games/{binary}   (or:  which {binary})",
            "",
            "Returning to menu in 5 seconds…",
        ]
        log(f"Game not found: {binary} — install with: sudo apt install -y {pkg_hint}")
        show_message(stdscr, msg, color_pair=1, duration=5.0)
        return

    # Replace the bare name with its resolved absolute path for Popen
    cmd_list = [resolved] + cmd_list[1:]

    log(f"Game start: {binary} -> {resolved}")
    game_t0 = time.time()
    curses.def_prog_mode()
    curses.endwin()
    _reset_terminal()
    os.system("clear")

    # SDL games need the kmsdrm video driver on the bare framebuffer console.
    # (Harmless for the SDL 1.2 ones — they ignore it — but correct for SDL2.)
    SDL_GAMES = {"chromium-bsu", "lbreakouthd",
                 "opentyrian", "supertux2"}
    is_sdl    = binary in SDL_GAMES

    # Controller-to-keys mapper. SDL games on the console also read the
    # keyboard via evdev and their native controller support is unreliable,
    # so we run the mapper for EVERY game. Its output goes to a log (not
    # DEVNULL) so a /dev/uinput permission error — the usual reason controls
    # don't work — is visible instead of silently swallowed.
    mapper_proc = None
    mapper_log  = None
    if EVDEV_OK:
        mapper = "/opt/pitv/controller-to-keys.py"
        if os.path.exists(mapper):
            try:
                mapper_log  = open("/tmp/pitv-mapper.log", "w")
                mapper_proc = subprocess.Popen(
                    ["python3", mapper, binary],   # binary → per-game key tweaks
                    stdout=mapper_log, stderr=subprocess.STDOUT,
                )
            except Exception as e:
                log(f"Mapper start failed: {e}")

    env = os.environ.copy()
    if is_sdl:
        env["SDL_VIDEODRIVER"] = "kmsdrm"
        env["SDL_AUDIODRIVER"]  = "alsa"

    # While the game runs the controller listener must stop injecting menu
    # commands — the mapper delivers movement as real key events instead.
    controller_mode = "GAME_EXTERNAL"
    _current_game   = binary
    game_log = None
    try:
        try:
            # Capture the game's stderr so a crash-on-launch (e.g. a game that
            # bails on this terminal) leaves a diagnosable trace in the log.
            game_log = open("/tmp/pitv-game.log", "w")
            proc = subprocess.Popen(_without_setgid(cmd_list) if is_sdl else cmd_list,
                                    env=env, stderr=game_log)
            _set_foreground_process(proc)
            game_key = next(
                (key for _label, commands, key, _two_player in GAME_OPTIONS
                 if commands and commands[0] == binary),
                None,
            )
            if game_key:
                _record_recent_game(game_key)
            _set_external_game_state(True)
        except Exception as e:
            log(f"ERROR launching {binary}: {e}")
            _reset_terminal()
            if mapper_proc: mapper_proc.terminate()
            curses.reset_prog_mode(); curses.curs_set(0)
            show_message(stdscr, ["LAUNCH ERROR", "", str(e)], color_pair=1, duration=3.0)
            return

        while True:
            _announcement_checkpoint()
            while input_queue:
                c = input_queue.pop(0)
                if c in ("BACK", "HOME"):
                    proc.terminate()
                    break
            if proc.poll() is not None:
                break
            time.sleep(0.1)

        if proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=2)
            except subprocess.TimeoutExpired: proc.kill()

        if mapper_proc and mapper_proc.poll() is None:
            mapper_proc.terminate()
    finally:
        _set_foreground_process(None)
        controller_mode = "MENU"
        _set_external_game_state(False)
        _clear_web_keyboard_lease()
        _current_game   = None
        for f in (mapper_log, game_log):
            if f:
                try: f.close()
                except Exception: pass

    log(f"Game stop: {binary} rc={proc.returncode} after {time.time()-game_t0:.1f}s")
    curses.reset_prog_mode(); curses.curs_set(0)


def run_snake(stdscr):
    """
    Built-in snake game.

    Replaces bsdgames' `snake`, which has no speed control and runs far too
    fast to actually play on a TV.  Because it's pure curses and reads the
    shared input_queue directly, D-pad LEFT/RIGHT, the analog sticks, the
    keyboard arrows and the CEC remote all steer the snake the same way —
    no controller-to-keys mapper needed.
    """
    global controller_mode
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        pitv_tvui.suspend_carousel()
    _record_recent_game("SNAKE")
    log("Snake: start (built-in)")
    controller_mode = "GAME_INTERNAL"
    input_queue.clear()

    curses.curs_set(0)
    stdscr.nodelay(True)

    DIRS   = {"UP": (0, -1), "DOWN": (0, 1), "LEFT": (-1, 0), "RIGHT": (1, 0)}
    quit_game = False
    apples    = 0            # food eaten
    speed_lvl = 0            # raised by the R button; never lowered
    final     = 0            # apples × speed bonus, computed at game over

    # Each logical cell is drawn 2 columns wide so the snake looks big and
    # chunky on a TV; blocks are solid (a reverse-video space in colour).
    CELL_W = 2

    # Speed model.  Seconds per step: starts gentle, and both the R button
    # (speed_lvl) and natural growth (apples) make it faster.  There is no
    # control that slows it back down.
    BASE_TICK   = 0.20
    MIN_TICK    = 0.06
    SPEED_STEP  = 0.020     # per R-button level
    GROW_STEP   = 0.003     # per apple
    MAX_SPEED   = 6         # R-button level cap

    def tick_for():
        return max(MIN_TICK, BASE_TICK - speed_lvl * SPEED_STEP - apples * GROW_STEP)

    def multiplier():
        # Small end-of-game bonus that grows with how fast you dared to go.
        return 1.0 + 0.15 * speed_lvl

    try:
        max_y, max_x = stdscr.getmaxyx()
        top, left    = 1, 1
        bottom       = max_y - 2          # leave a row for the status bar
        right        = max_x - 2
        gw           = (right - left + 1) // CELL_W   # logical columns
        gh           = bottom - top + 1               # logical rows
        if gw < 8 or gh < 6:
            show_message(stdscr, ["SCREEN TOO SMALL FOR SNAKE"],
                         color_pair=1, duration=2.0)
            return

        cx, cy      = gw // 2, gh // 2
        snake       = [(cx - 2, cy), (cx - 1, cy), (cx, cy)]   # tail … head
        direction   = (1, 0)                                   # committed heading
        pending_dir = direction                                # next turn to apply

        def place_food():
            while True:
                fx = random.randint(0, gw - 1)
                fy = random.randint(0, gh - 1)
                if (fx, fy) not in snake:
                    return (fx, fy)

        food      = place_food()
        last_step = time.time()

        BODY = curses.color_pair(2) | curses.A_REVERSE
        HEAD = curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD
        FOOD = curses.color_pair(1) | curses.A_REVERSE

        def draw_cell(lx, ly, attr):
            stdscr.addstr(top + ly, left + lx * CELL_W, " " * CELL_W, attr)

        while True:
            last_step += _announcement_checkpoint()
            # ── Keyboard (fed into the same queue as controller/CEC) ──
            try:
                ch = stdscr.getch()
                if ch != -1:
                    if   ch == curses.KEY_UP:    input_queue.append("UP")
                    elif ch == curses.KEY_DOWN:  input_queue.append("DOWN")
                    elif ch == curses.KEY_LEFT:  input_queue.append("LEFT")
                    elif ch == curses.KEY_RIGHT: input_queue.append("RIGHT")
                    elif ch in (ord("r"), ord("R"), ord("+")):
                        input_queue.append("SPEED")
                    elif ch in (27, ord("q")):   input_queue.append("BACK")
            except curses.error:
                pass

            # ── Drain queued input. Validate every turn against the committed
            # heading (not against each other) so chaining several inputs
            # inside one tick can never fold the snake back on itself. ──
            while input_queue:
                cmd = input_queue.pop(0)
                if cmd in ("BACK", "HOME"):
                    quit_game = True
                    break
                if cmd == "SPEED":
                    speed_lvl = min(MAX_SPEED, speed_lvl + 1)   # only speeds up
                elif cmd in DIRS:
                    d = DIRS[cmd]
                    if d[0] != -direction[0] or d[1] != -direction[1]:  # no U-turn
                        pending_dir = d
            if quit_game:
                break

            # ── Advance on the tick (commit exactly one turn per step) ──
            now = time.time()
            if now - last_step >= tick_for():
                last_step = now
                direction = pending_dir
                hx, hy = snake[-1]
                nx, ny = hx + direction[0], hy + direction[1]
                if (nx < 0 or nx >= gw or ny < 0 or ny >= gh
                        or (nx, ny) in snake):
                    break                                   # crash → game over
                snake.append((nx, ny))
                if (nx, ny) == food:
                    apples += 1
                    food    = place_food()
                else:
                    snake.pop(0)

            # ── Render ──
            stdscr.erase()
            try:
                stdscr.attron(curses.color_pair(2))
                stdscr.border()
                stdscr.attroff(curses.color_pair(2))
                draw_cell(food[0], food[1], FOOD)
                for i, (sx, sy) in enumerate(snake):
                    draw_cell(sx, sy, HEAD if i == len(snake) - 1 else BODY)
            except curses.error:
                pass
            live = int(round(apples * multiplier()))
            status = (f" SNAKE   Score: {live}   Speed: {speed_lvl}/{MAX_SPEED}"
                      f" (x{multiplier():.2f})   R: faster   B/BACK: quit ")
            try:
                stdscr.addstr(max_y - 1, 0, status.center(max_x - 1),
                              curses.A_REVERSE | curses.A_DIM)
            except curses.error:
                pass
            stdscr.refresh()
            time.sleep(0.01)

        final = int(round(apples * multiplier()))
        if not quit_game:
            show_message(stdscr,
                         ["GAME OVER", "",
                          f"Apples: {apples}   Speed bonus: x{multiplier():.2f}",
                          f"Score: {final}", "",
                          "Returning to menu…"],
                         color_pair=1, duration=3.0)
    finally:
        controller_mode = "MENU"
        input_queue.clear()
        stdscr.clear()
        log(f"Snake: stop (apples {apples}, speed {speed_lvl}, score {final})")


TTT_LINES = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]


def _ttt_wins(b, m):
    return any(b[a] == b[x] == b[y] == m for a, x, y in TTT_LINES)


def _ttt_ai(board, me, opp):
    """Pick a move: win if able, else block, else centre/corner/edge."""
    empties = [i for i in range(9) if not board[i]]
    for i in empties:
        b = board[:]; b[i] = me
        if _ttt_wins(b, me):
            return i
    for i in empties:
        b = board[:]; b[i] = opp
        if _ttt_wins(b, opp):
            return i
    for i in (4, 0, 2, 6, 8, 1, 3, 5, 7):
        if i in empties:
            return i
    return None


def run_noughts(stdscr, vs_computer=False):
    """Built-in Noughts & Crosses. Single-player (X = you, O = the computer)
    or 2-player hotseat (X then O).

    Like Snake it reads the shared input_queue, so the controller, the CEC
    remote AND the Apple Home / Control-Centre remote all drive it — no
    external binary, so nothing to install or crash.
    """
    global controller_mode
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        pitv_tvui.suspend_carousel()
    _record_recent_game("TICTACTOE")
    log(f"Noughts & Crosses: start ({'1P vs CPU' if vs_computer else '2P'})")
    controller_mode = "GAME_INTERNAL"
    input_queue.clear()
    curses.curs_set(0)
    stdscr.nodelay(True)

    board  = [""] * 9
    cur    = 4
    turn   = "X"
    winner = None

    def check():
        for a, b, c in TTT_LINES:
            if board[a] and board[a] == board[b] == board[c]:
                return board[a]
        return "draw" if all(board) else None

    try:
        while True:
            _announcement_checkpoint()
            # Computer's move (single-player: you are X, the computer is O).
            if vs_computer and turn == "O" and not winner:
                time.sleep(0.4)
                mv = _ttt_ai(board, "O", "X")
                if mv is not None:
                    board[mv] = "O"
                    winner = check()
                    if not winner:
                        turn = "X"

            try:
                ch = stdscr.getch()
                if ch != -1:
                    if   ch == curses.KEY_UP:     input_queue.append("UP")
                    elif ch == curses.KEY_DOWN:   input_queue.append("DOWN")
                    elif ch == curses.KEY_LEFT:   input_queue.append("LEFT")
                    elif ch == curses.KEY_RIGHT:  input_queue.append("RIGHT")
                    elif ch in (10, 13, ord(" ")): input_queue.append("SELECT")
                    elif ch in (27, ord("q")):    input_queue.append("BACK")
            except curses.error:
                pass

            quit_game = False
            while input_queue:
                cmd = input_queue.pop(0)
                if cmd in ("BACK", "HOME"):
                    quit_game = True
                    break
                if winner:
                    if cmd == "SELECT":          # play again
                        board = [""] * 9; cur = 4; turn = "X"; winner = None
                    continue
                # In single-player, only place on your (X) turn.
                if vs_computer and turn != "X":
                    continue
                r, c = cur // 3, cur % 3
                if   cmd == "UP"    and r > 0: cur -= 3
                elif cmd == "DOWN"  and r < 2: cur += 3
                elif cmd == "LEFT"  and c > 0: cur -= 1
                elif cmd == "RIGHT" and c < 2: cur += 1
                elif cmd == "SELECT" and not board[cur]:
                    board[cur] = turn
                    winner = check()
                    if not winner:
                        turn = "O" if turn == "X" else "X"
            if quit_game:
                break

            # ── Render ──
            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()
            oy, ox = max_y // 2 - 3, max_x // 2 - 5

            def put(y, x, s, a=0):
                try: stdscr.addstr(y, x, s, a)
                except curses.error: pass

            title = ("NOUGHTS & CROSSES  (vs Computer)" if vs_computer
                     else "NOUGHTS & CROSSES  (2 Player)")
            put(oy - 2, max(0, (max_x - len(title)) // 2), title,
                curses.color_pair(2) | curses.A_BOLD)
            for r in range(3):
                for c in range(3):
                    i = r * 3 + c
                    y, x = oy + r * 2, ox + c * 4
                    a = curses.A_BOLD
                    if i == cur and not winner:
                        a |= curses.A_REVERSE
                    if   board[i] == "X": a |= curses.color_pair(5)
                    elif board[i] == "O": a |= curses.color_pair(1)
                    put(y, x, f" {board[i] or ' '} ", a)
                    if c < 2: put(y, x + 3, "|")
                if r < 2:
                    put(oy + r * 2 + 1, ox, "-----------")

            if winner == "draw":
                msg = " Draw!   A/SELECT: play again    B/BACK: quit "
            elif winner:
                if vs_computer:
                    who = "You win!" if winner == "X" else "Computer wins!"
                else:
                    who = f"{winner} wins!"
                msg = f" {who}   A/SELECT: play again    B/BACK: quit "
            else:
                if vs_computer:
                    turn_txt = "Your turn (X)" if turn == "X" else "Computer…"
                else:
                    turn_txt = f"Turn: {turn}"
                msg = (f" {turn_txt}    D-pad/Stick: move    A/SELECT: place"
                       f"    B/BACK: quit ")
            put(max_y - 1, 0, msg.center(max_x - 1),
                curses.A_REVERSE | curses.A_DIM)
            stdscr.refresh()
            time.sleep(0.02)
    finally:
        controller_mode = "MENU"
        input_queue.clear()
        stdscr.clear()
        log("Noughts & Crosses: stop")


# ─────────────────────────────────────────────────────────────────────
# AIRPLAY RECEIVERS
#
# Stream Music and Screen Mirror are deliberately two different receivers:
#
#   * Stream Music runs Shairport Sync only. It advertises an AirPlay 2
#     *audio* receiver, so iPhones list PiTV as a speaker and never offer it
#     under Screen Mirroring.
#   * Screen Mirror runs UxPlay, which advertises AirPlay video. It uses a
#     different AirPlay device ID from Shairport Sync, so iOS cannot confuse
#     the cached capabilities of one with the other.
#
# Only one receiver runs at a time, and only while its screen is open.
# ─────────────────────────────────────────────────────────────────────

AIRPLAY_NAME = "PiTV"

# Both receivers run a little ahead of the menu's own threads so that a
# busy moment in PiTV (rendering, CEC polling) cannot starve the audio path.
# This needs LimitNICE in pitv-menu.service; without it nothing changes.
RECEIVER_NICE = -10

MIRROR_LOG = "/tmp/uxplay.log"
MIRROR_DACP = "/tmp/pitv-mirror-dacp"
# The phone fits its picture inside this box at its own aspect ratio (a
# portrait iPhone arrives roughly 332x720, a landscape one 1280x590). 720p is
# deliberately modest: it keeps Wi-Fi bitrate, decoder memory (CMA) and the
# Zero 2 W's memory bandwidth comfortable. The TV-side scaling is free on the
# KMS path because the display hardware does it.
MIRROR_SIZE = (1280, 720)
MIRROR_FPS_KMS = 30
MIRROR_FPS_FBDEV = 25
MIRROR_OUTPUTS = ("auto", "kms", "fbdev")

# Set once KMS output has failed in this menu process, so later sessions go
# straight to the framebuffer fallback instead of failing again.
_mirror_kms_failed = False
_mirror_hw_decoder = None   # cached: bool once probed


def _receiver_priority_prefix() -> list:
    """Return a `nice` prefix when the service is allowed to raise priority."""
    try:
        import resource
        soft, _hard = resource.getrlimit(resource.RLIMIT_NICE)
    except (ImportError, AttributeError, ValueError, OSError):
        return []
    # RLIMIT_NICE n permits niceness down to 20 - n.
    if soft != resource.RLIM_INFINITY and soft < 20 - RECEIVER_NICE:
        return []
    nice_bin = shutil.which("nice") or ("/usr/bin/nice" if os.path.exists("/usr/bin/nice") else None)
    return [nice_bin, "-n", str(RECEIVER_NICE)] if nice_bin else []


def _stop_process(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
    except OSError:
        pass


def _close_quietly(handle) -> None:
    if handle not in (None, subprocess.DEVNULL):
        try:
            handle.close()
        except OSError:
            pass


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _render_v2_view(state: dict) -> None:
    """Render a full-screen V2 page, using the menu's normal error handling."""
    if not _ensure_v2_renderer():
        _wait_for_v2_renderer()
        return
    try:
        pitv_tvui.render(state, log_fn=log)
        _mark_v2_render_success()
    except Exception as exc:
        _handle_v2_render_error(exc)


def _draw_text_page(stdscr, lines, footer="BACK  RETURN TO PiTV") -> None:
    """Classic (Version 1) text page for the AirPlay screens."""
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    attr = curses.color_pair(2) | curses.A_BOLD
    width = max(8, max_x - 4)
    wrapped = []
    for line in lines:
        wrapped.extend([line[i:i + width] for i in range(0, max(1, len(line)), width)] or [""])
    start_y = max(0, (max_y - len(wrapped)) // 2)
    for n, line in enumerate(wrapped):
        x = max(0, (max_x - len(line)) // 2)
        try:
            stdscr.addstr(start_y + n, x, line[:max_x - x], attr)
        except curses.error:
            pass
    try:
        stdscr.addstr(max_y - 1, 0, footer.center(max_x - 1), curses.A_DIM)
    except curses.error:
        pass
    stdscr.refresh()


def _receiver_wants_exit(stdscr) -> bool:
    """Consume pending input; True when the viewer pressed BACK or HOME."""
    wants_exit = False
    while input_queue:
        command = input_queue.pop(0)
        if command in ("BACK", "HOME"):
            wants_exit = True
    try:
        ch = stdscr.getch()
        if ch in (27, ord("q"), ord("b"), ord("B")):
            wants_exit = True
    except curses.error:
        pass
    return wants_exit


# ── Stream Music: Shairport Sync AirPlay 2 speaker ──────────────────

def run_music(stdscr):
    """
    AirPlay 2 speaker and its now-playing screen.

    Shairport Sync (built by deploy.sh with AirPlay 2 + metadata-pipe support,
    timed by the nqptp service) is the only backend. There is intentionally no
    UxPlay fallback any more: UxPlay always advertises video, which is what
    made PiTV appear under Screen Mirroring while in Stream Music.
    """
    global controller_mode
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        pitv_tvui.suspend_carousel()

    SHAIRPORT_LOG = "/tmp/shairport-sync.log"
    META_PIPE = "/tmp/pitv-shairport-metadata"

    state = {"connected": False, "device": "", "title": "", "artist": ""}
    state_lock = threading.Lock()
    stop_event = threading.Event()
    metadata_thread = None
    metadata_fd = None
    proc = None
    logf = None
    controller_mode_backup = controller_mode
    last_drawn = None

    def _read_metadata(fd):
        import base64
        import select
        import xml.etree.ElementTree as ET

        pending = b""

        def _decode_hex(value):
            try:
                return bytes.fromhex(value.strip()).decode("ascii", errors="replace")
            except (ValueError, UnicodeError):
                return ""

        def _consume(raw_item):
            try:
                root = ET.fromstring(raw_item)
                item_type = _decode_hex(root.findtext("type", ""))
                code = _decode_hex(root.findtext("code", ""))
                data = base64.b64decode(root.findtext("data", "") or "").decode(
                    "utf-8", errors="replace").strip()
            except Exception:
                return
            with state_lock:
                if item_type == "core":
                    if code == "minm":
                        state["title"] = data
                    elif code == "asar":
                        state["artist"] = data
                elif item_type == "ssnc":
                    if code == "snam":
                        state["device"] = data
                        state["connected"] = True
                    elif code in ("conn", "clip", "pbeg", "prsm"):
                        state["connected"] = True
                        if code == "pbeg":
                            state["title"] = ""
                            state["artist"] = ""
                    elif code == "disc":
                        state.update(connected=False, device="", title="", artist="")

        while not stop_event.is_set():
            try:
                readable, _, _ = select.select([fd], [], [], 0.25)
            except (OSError, ValueError):
                return
            if not readable:
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                return
            if not chunk:
                time.sleep(0.05)
                continue
            pending += chunk
            while True:
                start = pending.find(b"<item>")
                if start < 0:
                    pending = pending[-8:]   # keep a possibly split opener
                    break
                pending = pending[start:]
                end = pending.find(b"</item>")
                if end < 0:
                    break
                item = pending[:end + len(b"</item>")]
                pending = pending[end + len(b"</item>"):]
                _consume(item)

    def _draw(error=""):
        nonlocal last_drawn
        with state_lock:
            snapshot = (bool(state["connected"]), state["device"], state["title"],
                        state["artist"], error)
        if snapshot == last_drawn:
            return
        last_drawn = snapshot
        connected, device, title, artist, error = snapshot
        if UI_VERSION == "2":
            _render_v2_view({
                "view": "MUSIC",
                "music_connected": connected,
                "music_device": device,
                "music_title": title,
                "music_artist": artist,
                "music_error": error,
            })
            return
        if error:
            lines = ["STREAM MUSIC", "", error]
        elif not connected:
            lines = ["STREAM MUSIC", "",
                     "Choose PiTV as the speaker in your device's AirPlay menu."]
        elif title:
            lines = ["STREAM MUSIC", "", title] + ([artist] if artist else [])
        else:
            lines = ["STREAM MUSIC", "", f"{device or 'Device'} is connected.",
                     "Start playing audio."]
        _draw_text_page(stdscr, lines)

    def _wait_for_exit_after_error(message):
        log(f"Music receiver: {message}")
        _draw(message)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not _receiver_wants_exit(stdscr):
            time.sleep(0.1)

    _remove_quietly(META_PIPE)
    try:
        stdscr.nodelay(True)
        controller_mode = "MENU"
        shairport_bin = resolve_binary("shairport-sync")
        if not shairport_bin:
            _wait_for_exit_after_error(
                "Shairport Sync is not installed. Run ./deploy.sh to install it.")
            return

        os.mkfifo(META_PIPE, 0o600)
        # Holding both FIFO ends open avoids an EOF spin before a sender connects.
        metadata_fd = os.open(META_PIPE, os.O_RDWR | os.O_NONBLOCK)
        metadata_thread = threading.Thread(
            target=_read_metadata, args=(metadata_fd,),
            name="pitv-shairport-metadata", daemon=True)
        metadata_thread.start()

        logf = open(SHAIRPORT_LOG, "w", encoding="utf-8")
        command = _receiver_priority_prefix() + [
            shairport_bin,
            "-a", AIRPLAY_NAME,
            "--service-type=airplay2",
            "-o", "alsa",
            "-M",
            f"--metadata-pipename={META_PIPE}",
        ]
        proc = subprocess.Popen(command, stdout=logf, stderr=subprocess.STDOUT)
        log("Music receiver: Shairport Sync AirPlay 2 speaker started"
            + (f" (nice {RECEIVER_NICE})" if command[0].endswith("nice") else ""))

        _draw()
        while True:
            _announcement_checkpoint()
            if _receiver_wants_exit(stdscr):
                break
            if proc.poll() is not None:
                code = proc.returncode
                proc = None
                _wait_for_exit_after_error(
                    f"The AirPlay speaker stopped (exit {code}). "
                    "Check that the nqptp service is running; log: /tmp/shairport-sync.log")
                break
            _draw()
            time.sleep(0.15)
    except Exception as exc:
        log(f"ERROR in music receiver: {type(exc).__name__}: {exc}")
    finally:
        controller_mode = controller_mode_backup
        input_queue.clear()
        _stop_process(proc)
        _close_quietly(logf)
        stop_event.set()
        if metadata_thread is not None:
            metadata_thread.join(timeout=1.0)
        if metadata_fd is not None:
            try:
                os.close(metadata_fd)
            except OSError:
                pass
        _remove_quietly(META_PIPE)
        # The main loop relies on non-blocking input; never leave it blocking.
        stdscr.nodelay(True)
        stdscr.clear()
        if UI_VERSION == "2" and pitv_tvui is not None:
            try:
                pitv_tvui.reset_cache()
            except Exception:
                pass
        else:
            stdscr.refresh()
        log("Music receiver: stopped")


# ── Screen Mirror: UxPlay with hardware video output ────────────────

def _mirror_output_setting() -> str:
    try:
        value = str(pitv_state.read_value("MIRROR_OUTPUT", "auto")).strip().lower()
    except Exception:
        value = "auto"
    return value if value in MIRROR_OUTPUTS else "auto"


def _mirror_has_hw_decoder() -> bool:
    """True when GStreamer can use the Pi's Broadcom V4L2 H.264 decoder."""
    global _mirror_hw_decoder
    if _mirror_hw_decoder is None:
        try:
            _mirror_hw_decoder = subprocess.run(
                ["gst-inspect-1.0", "v4l2h264dec"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, check=False,
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _mirror_hw_decoder = False
    return bool(_mirror_hw_decoder)


def _mirror_device_id() -> str:
    """A stable, locally administered MAC used as UxPlay's AirPlay device ID.

    Shairport Sync identifies itself with the Pi's real MAC. Giving UxPlay a
    different (but stable) ID stops iOS merging the speaker and the mirroring
    receiver into one cached device.
    """
    import hashlib
    seed = ""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path, "r", encoding="ascii") as f:
                seed = f.read().strip()
            if seed:
                break
        except OSError:
            continue
    digest = bytearray(hashlib.sha256(("pitv-mirror:" + (seed or "pitv")).encode()).digest()[:6])
    digest[0] = (digest[0] & 0xFC) | 0x02   # unicast, locally administered
    return ":".join(f"{b:02x}" for b in digest)


def _mirror_uxplay_args(output: str, hw_decoder: bool, screen_size: tuple) -> list:
    """Build UxPlay's arguments for one video output path.

    kms   – the decoded frames go straight to a hardware display plane
            (zero-copy). kmssink fits each frame inside the screen at its own
            aspect ratio and re-fits it whenever the phone rotates and the
            stream changes shape. No mode switch, no fixed rectangle.
    fbdev – compatibility path for systems without a usable KMS plane. The
            frame is padded (not stretched) into a fixed 16:9 box, so a
            rotation can never leave stale edges, then the Pi's ISP scales
            and colour-converts it to the framebuffer in hardware.
    """
    box_w, box_h = MIRROR_SIZE
    screen_w, screen_h = screen_size
    args = [
        "-n", AIRPLAY_NAME, "-nh",
        "-m", _mirror_device_id(),
        "-s", f"{box_w}x{box_h}",
        "-fps", str(MIRROR_FPS_KMS if output == "kms" else MIRROR_FPS_FBDEV),
        # Show audio and video as soon as they arrive: lowest latency and the
        # least work for the Zero 2 W. Both paths are near-real-time anyway.
        "-vsync", "no",
        # Never insert UxPlay's optional full-frame RGB conversion: on a Zero
        # 2 W that would be an expensive CPU copy of every frame.
        "-srgb", "no",
        "-reset", "5",
        "-nofreeze",
        "-nohold",
        "-dacp", MIRROR_DACP,
    ]
    if output == "kms":
        if hw_decoder:
            args += ["-v4l2", "-bt709"]
        args += ["-vs", "kmssink driver-name=vc4"]
        return args

    letterbox = (
        "videoconvert ! videobox autocrop=true ! "
        f"video/x-raw,format=I420,width={box_w},height={box_h},pixel-aspect-ratio=1/1"
    )
    if hw_decoder:
        args += ["-vd", "v4l2h264dec", "-bt709",
                 "-vc", f"{letterbox} ! v4l2convert ! "
                        f"video/x-raw,width={screen_w},height={screen_h}"]
    else:
        # Software decode is a last resort; keep the picture at 720p and let
        # fbdevsink centre it rather than scaling on the CPU.
        args += ["-avdec", "-vc", f"{letterbox} ! videoconvert"]
    args += ["-vs", "fbdevsink device=/dev/fb0"]
    return args


def run_screen_mirror(stdscr):
    """
    AirPlay Screen Mirroring via UxPlay.

    The PiTV waiting page is shown until the phone starts sending video. Then
    the framebuffer is blanked (so the borders around the phone are black) and
    the menu stops drawing entirely; the decoder and display hardware do the
    work. Disconnecting returns to the waiting page; BACK/HOME stops.
    """
    global controller_mode, _mirror_kms_failed
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        pitv_tvui.suspend_carousel()

    controller_mode_backup = controller_mode
    proc = None
    logf = None
    log_pos = 0
    status = "waiting"          # waiting | connecting | streaming | error
    device = ""
    message = ""
    output = "kms"
    dacp_seen = False
    started_at = 0.0
    last_drawn = None

    def _choose_output():
        setting = _mirror_output_setting()
        if setting in ("kms", "fbdev"):
            return setting
        return "fbdev" if _mirror_kms_failed else "kms"

    def _start(selected):
        nonlocal proc, logf, log_pos, output, dacp_seen, started_at
        output = selected
        screen = (1920, 1080)
        try:
            geometry = pitv_framebuffer.blank_for_external_video()
            screen = (int(geometry["width"]), int(geometry["height"]))
        except Exception as exc:
            log(f"Mirror: could not read framebuffer geometry: {type(exc).__name__}: {exc}")
        hw = _mirror_has_hw_decoder()
        _remove_quietly(MIRROR_DACP)
        logf = open(MIRROR_LOG, "w", encoding="utf-8")
        log_pos = 0
        dacp_seen = False
        command = (_receiver_priority_prefix()
                   + ["stdbuf", "-oL", "-eL", uxplay_bin]
                   + _mirror_uxplay_args(output, hw, screen))
        proc = subprocess.Popen(command, stdout=logf, stderr=subprocess.STDOUT)
        _set_foreground_process(proc, pausable=False)
        started_at = time.monotonic()
        log(f"Mirror: UxPlay started; output={output}; "
            f"decoder={'V4L2 hardware' if hw else 'software'}; "
            f"stream box {MIRROR_SIZE[0]}x{MIRROR_SIZE[1]}; screen {screen[0]}x{screen[1]}")

    def _stop():
        nonlocal proc, logf
        _set_foreground_process(None)
        _stop_process(proc)
        proc = None
        _close_quietly(logf)
        logf = None
        _remove_quietly(MIRROR_DACP)

    def _new_log_lines():
        nonlocal log_pos
        try:
            with open(MIRROR_LOG, "r", encoding="utf-8", errors="replace") as f:
                f.seek(log_pos)
                data = f.read(65536)
                log_pos = f.tell()
        except OSError:
            return []
        return data.splitlines()

    def _draw():
        nonlocal last_drawn
        snapshot = (status, device, message)
        if snapshot == last_drawn or status == "streaming":
            return
        last_drawn = snapshot
        if UI_VERSION == "2":
            _render_v2_view({
                "view": "SCREEN_MIRROR",
                "mirror_status": status,
                "mirror_device": device,
                "mirror_name": AIRPLAY_NAME,
                "mirror_message": message,
            })
            return
        if status == "connecting":
            lines = ["SCREEN MIRROR", "", f"{device or 'Your device'} is connecting..."]
        elif status == "error":
            lines = ["SCREEN MIRROR", "", message or "Screen mirroring stopped."]
        else:
            lines = ["SCREEN MIRROR", "",
                     f"Control Centre > Screen Mirroring > {AIRPLAY_NAME}"]
            if message:
                lines += ["", message]
        _draw_text_page(stdscr, lines, "BACK  STOP MIRRORING")

    def _begin_streaming():
        nonlocal status, last_drawn, message
        status = "streaming"
        message = ""
        last_drawn = None
        # Black, page-0 framebuffer underneath the video: the letterbox
        # borders are black and fbdevsink writes to the visible page.
        try:
            pitv_framebuffer.blank_for_external_video()
        except Exception as exc:
            log(f"Mirror: could not blank framebuffer: {type(exc).__name__}: {exc}")
        log(f"Mirror: streaming from {device or 'client'} via {output}")

    def _back_to_waiting(reason):
        nonlocal status, device, last_drawn
        if status == "streaming" and UI_VERSION == "2" and pitv_tvui is not None:
            try:
                pitv_tvui.reset_cache()
            except Exception:
                pass
        if status != "waiting":
            log(f"Mirror: {reason}")
        status = "waiting"
        device = ""
        last_drawn = None

    def _fall_back_to_fbdev(reason):
        nonlocal status, message, last_drawn
        global _mirror_kms_failed
        _mirror_kms_failed = True
        log(f"Mirror: KMS output failed ({reason}); switching to framebuffer output")
        _stop()
        _back_to_waiting("restarting receiver")
        message = "Switched to compatibility video output: choose PiTV again on your device."
        _start("fbdev")
        last_drawn = None

    uxplay_bin = resolve_binary("uxplay")
    try:
        stdscr.nodelay(True)
        controller_mode = "MENU"
        if not uxplay_bin:
            status, message = "error", "UxPlay is not installed. Run ./deploy.sh to install it."
            log("Mirror: " + message)
            _draw()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and not _receiver_wants_exit(stdscr):
                time.sleep(0.1)
            return

        _start(_choose_output())
        _draw()

        while True:
            _announcement_checkpoint()
            if _receiver_wants_exit(stdscr):
                break

            if proc.poll() is not None:
                code = proc.returncode
                log(f"Mirror: UxPlay exited with code {code} (output={output})")
                early = time.monotonic() - started_at < 20
                if output == "kms" and _mirror_output_setting() == "auto" and (early or status == "streaming"):
                    _fall_back_to_fbdev(f"UxPlay exit {code}")
                    continue
                _stop()
                status, message, last_drawn = "error", f"The receiver exited (code {code}).", None
                _draw()
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline and not _receiver_wants_exit(stdscr):
                    time.sleep(0.1)
                break

            restart = None
            for line in _new_log_lines():
                match = re.search(r"connection request from (.*?) \((.*?)\) with deviceID", line)
                if match:
                    device = match.group(1).strip()
                    if status != "streaming":
                        status = "connecting"
                        message = ""
                elif "Begin streaming to GStreamer video pipeline" in line:
                    if status != "streaming":
                        _begin_streaming()
                elif "GStreamer error (video)" in line:
                    log("Mirror: " + line.strip()[:200])
                    if output == "kms" and _mirror_output_setting() == "auto":
                        restart = line.strip()
                elif "lost connection with client" in line:
                    _back_to_waiting("client connection lost")
            if restart:
                _fall_back_to_fbdev(restart[:120])
                continue

            # UxPlay writes the DACP file while a client is connected and
            # removes it when the last connection closes (phone stopped).
            if os.path.exists(MIRROR_DACP):
                dacp_seen = True
            elif dacp_seen:
                dacp_seen = False
                _back_to_waiting("client disconnected")

            _draw()
            # Nothing else to do while video plays; poll lightly.
            time.sleep(0.25 if status == "streaming" else 0.12)
    except Exception as exc:
        log(f"ERROR in screen mirror: {type(exc).__name__}: {exc}")
    finally:
        controller_mode = controller_mode_backup
        input_queue.clear()
        _stop()
        stdscr.nodelay(True)
        stdscr.clear()
        if UI_VERSION == "2" and pitv_tvui is not None:
            try:
                pitv_framebuffer.clear_framebuffer()
            except Exception:
                pass
            try:
                pitv_tvui.reset_cache()
            except Exception:
                pass
        else:
            stdscr.refresh()
        log("Mirror: stopped")


# ─────────────────────────────────────────────────────────────────────
# BUILT-IN RENDERERS
# ─────────────────────────────────────────────────────────────────────

def render_starfield(stdscr, frame):
    max_y, max_x = stdscr.getmaxyx()
    if not hasattr(render_starfield, "stars"):
        render_starfield.stars = [
            [random.uniform(-1,1), random.uniform(-1,1), random.uniform(0.1,1.0)]
            for _ in range(80)
        ]
    cx, cy = max_x // 2, max_y // 2
    for star in render_starfield.stars:
        star[2] -= 0.03
        if star[2] <= 0:
            star[0] = random.uniform(-1,1)
            star[1] = random.uniform(-1,1)
            star[2] = 1.0
        sx = int(cx + (star[0]/star[2])*(cx/1.5))
        sy = int(cy + (star[1]/star[2])*(cy/1.5))
        ch = "." if star[2]>0.6 else ("*" if star[2]>0.3 else "#")
        if 0<=sx<max_x and 0<=sy<max_y:
            try: stdscr.addch(sy, sx, ch, curses.color_pair(3))
            except curses.error: pass


def render_clock(stdscr, frame):
    max_y, max_x = stdscr.getmaxyx()
    time_str = time.strftime("%H:%M:%S")
    B = "\u2588"
    font = {
        "0":["  BBBBBBB  "," BBB   BBB ","BBB     BBB","BBB     BBB","BBB     BBB"," BBB   BBB ","  BBBBBBB  "],
        "1":["      BBB","    BBBBB","      BBB","      BBB","      BBB","      BBB","   BBBBBBB"],
        "2":["  BBBBBBB  "," BBB   BBB ","       BBB ","  BBBBBBB  "," BBB       "," BBB   BBB ","  BBBBBBB  "],
        "3":["  BBBBBBB  "," BBB   BBB ","       BBB ","   BBBBBB  ","       BBB "," BBB   BBB ","  BBBBBBB  "],
        "4":[" BBB   BBB "," BBB   BBB "," BBB   BBB ","  BBBBBBB  ","       BBB ","       BBB ","      BBB  "],
        "5":["  BBBBBBB  "," BBB       "," BBBBBBB   ","       BBB ","       BBB "," BBB   BBB ","  BBBBBBB  "],
        "6":["  BBBBBBB  "," BBB   BBB "," BBB       "," BBBBBBBBB "," BBB   BBB "," BBB   BBB ","  BBBBBBB  "],
        "7":[" BBBBBBBBBBB"," BBB   BBB ","       BBB ","      BBB  ","     BBB   ","    BBB    ","   BBB     "],
        "8":["  BBBBBBB  "," BBB   BBB "," BBB   BBB ","  BBBBBBB  "," BBB   BBB "," BBB   BBB ","  BBBBBBB  "],
        "9":["  BBBBBBB  "," BBB   BBB "," BBB   BBB ","  BBBBBBBBB","       BBB "," BBB   BBB ","  BBBBBBB  "],
        ":":["   "," B "," B ","   "," B "," B ","   "],
    }
    font = {k:[r.replace("B",B) for r in v] for k,v in font.items()}
    cw = 11
    # Compute actual rendered width from first row (colon is 3 wide, not 11)
    total_w = sum(len(font.get(ch,[" "*cw]*7)[0]) for ch in time_str) + (len(time_str)-1)
    sx = max(0, (max_x - total_w) // 2)
    sy = max(0, (max_y - 7)       // 2)
    for row in range(7):
        line = "".join(
            (" " if i>0 else "") + font.get(ch,[" "*cw]*7)[row]
            for i,ch in enumerate(time_str)
        )
        try:
            stdscr.addstr(sy+row, sx, line, curses.color_pair(4)|curses.A_BOLD)
        except curses.error:
            pass


def render_clock_stars(stdscr, frame):
    render_starfield(stdscr, frame)
    render_clock(stdscr, frame)


def render_matrix(stdscr, frame):
    """
    Matrix digital rain with 8-level intensity fade (~7-8 char trail).
    Updates every 2nd frame (~6 fps); cells at 0 are explicitly blanked.
    """
    if frame % 2 != 0:
        return

    max_y, max_x = stdscr.getmaxyx()
    CHARSET = "0123456789ABCDEF@#$%&*"
    # 8 intensity levels: 1=dimmest tail, 8=bright white head
    IATTR = [
        curses.color_pair(2)|curses.A_DIM,   # 1
        curses.color_pair(2)|curses.A_DIM,   # 2
        curses.color_pair(2),                 # 3
        curses.color_pair(2),                 # 4
        curses.color_pair(2)|curses.A_BOLD,  # 5
        curses.color_pair(2)|curses.A_BOLD,  # 6
        curses.color_pair(4),                 # 7
        curses.color_pair(4)|curses.A_BOLD,  # 8 — white head
    ]
    cols = max_x // 2

    if (not hasattr(render_matrix,"grid")
            or render_matrix.grid_size != (max_y, cols)):
        render_matrix.grid      = [[0]*cols for _ in range(max_y)]
        render_matrix.cell_char = [[" "]*cols for _ in range(max_y)]
        render_matrix.drops     = [random.randint(-max_y,0) for _ in range(cols)]
        render_matrix.grid_size = (max_y, cols)

    grid  = render_matrix.grid
    cchar = render_matrix.cell_char
    drops = render_matrix.drops

    # Fade all cells
    for r in range(max_y):
        for c in range(cols):
            if grid[r][c] > 0:
                grid[r][c] -= 1

    # Advance drops; stamp head at max intensity
    for c in range(cols):
        y = drops[c]
        if 0 <= y < max_y:
            grid[y][c]  = 8
            cchar[y][c] = random.choice(CHARSET)
        drops[c] += 1
        if drops[c] >= max_y or random.random() < 0.04:
            drops[c] = random.randint(-max_y//2, 0)

    # Render
    for r in range(max_y):
        for c in range(cols):
            x   = c * 2
            lvl = grid[r][c]
            try:
                if lvl > 0:
                    stdscr.addch(r, x, cchar[r][c], IATTR[lvl-1])
                else:
                    stdscr.addch(r, x, " ")
            except curses.error:
                pass


# Patch callables into ART_OPTIONS after function definitions
ART_OPTIONS[1] = ("CLOCK + STARS", render_clock_stars, "CLOCK")
ART_OPTIONS[2] = ("MATRIX RAIN",   render_matrix,      "MATRIX")


# ─────────────────────────────────────────────────────────────────────
# LOG PANEL
# ─────────────────────────────────────────────────────────────────────

def draw_log_panel(stdscr):
    if not log_visible:
        return
    max_y, max_x = stdscr.getmaxyx()
    sep_y = max_y - LOG_PANEL_LINES - 1
    if sep_y < 2:
        return
    try:
        stdscr.addstr(sep_y, 0, "-"*(max_x-1), curses.color_pair(3)|curses.A_DIM)
    except curses.error:
        pass
    for i, entry in enumerate(LOG_BUFFER[-(LOG_PANEL_LINES):]):
        y = sep_y + 1 + i
        if y < max_y:
            try:
                stdscr.addstr(y, 1, entry[:max_x-2], curses.color_pair(3)|curses.A_DIM)
            except curses.error:
                pass


# ─────────────────────────────────────────────────────────────────────
# MENU / VIEW RENDERERS
# ─────────────────────────────────────────────────────────────────────

_LOG_GUARD = LOG_PANEL_LINES + 2


# ─────────────────────────────────────────────────────────────────────
# MODERN TV INTERFACE (version 2)
# ─────────────────────────────────────────────────────────────────────

MODERN_HOME_ITEMS = [
    ("FIRE", "SCREENSAVER", "A live, animated text-fire effect."),
    ("CLOCK + STARS", "AMBIENT", "A large clock over a moving starfield."),
    ("MATRIX RAIN", "AMBIENT", "A flowing green-code screensaver."),
    ("STREAM MUSIC", "AIRPLAY", "Use PiTV as an AirPlay speaker."),
    ("SCREEN MIRROR", "AIRPLAY", "Mirror an iPhone or iPad screen."),
    ("GAMES", "LIBRARY", "Open the full PIN-protected games library."),
]

GAME_DESCRIPTIONS = {
    "IMPOSTER": "A secret-word party game with hidden roles and voting.",
    "2048": "Slide numbered tiles together to reach 2048.",
    "BOULDERDASH": "Dig through earth, collect gems and avoid falling rocks.",
    "BREAKOUT": "Break the wall of bricks with the bouncing ball.",
    "CURSEOFWAR": "A fast real-time strategy game against the computer.",
    "DOPEWARS": "Buy low, sell high and try to survive the market.",
    "CRAWL": "Explore a procedurally generated dungeon.",
    "MINESWEEPER": "Clear the board without hitting a mine.",
    "MOONBUGGY": "Drive across the lunar surface and jump the craters.",
    "NETHACK": "Explore a classic, turn-based roguelike dungeon.",
    "TICTACTOE": "Play locally against a friend or the computer.",
    "SNAKE": "Guide the snake, collect food and avoid yourself.",
    "INVADERS": "Defend the planet from waves of invaders.",
    "SHOOTER": "A fast arcade space-shooter.",
    "SUPERTUX": "Run and jump through a colourful platform world.",
    "TETRIS": "Clear lines in classic falling-block Tetris.",
    "TYRIAN": "A classic vertical scrolling space-shooter.",
}


def _modern_add(stdscr, y, x, text, attr=0):
    """Clipped curses drawing; handles small displays and bottom-right cells."""
    try:
        height, width = stdscr.getmaxyx()
        if y < 0 or y >= height or x < 0 or x >= width:
            return
        text = str(text)
        max_len = max(0, width - x)
        if y == height - 1:
            max_len = max(0, max_len - 1)
        text = text[:max_len]
        if text:
            stdscr.addstr(y, x, text, attr)
    except (curses.error, UnicodeError):
        pass


def _modern_columns(width, wanted=4):
    """Choose a grid width that remains readable on smaller consoles."""
    can_fit = max(1, (width - 4 + 2) // 14)
    return max(1, min(int(wanted), can_fit))


def _modern_grid_move(index, command, item_count, columns):
    """Move like a TV app: left/right across tiles, up/down between rows."""
    if item_count <= 0:
        return 0
    index = max(0, min(int(index), item_count - 1))
    columns = max(1, int(columns))
    row, col = divmod(index, columns)
    last_row = (item_count - 1) // columns
    if command == "LEFT":
        col = max(0, col - 1)
    elif command == "RIGHT":
        col = min(columns - 1, col + 1)
    elif command == "UP":
        row = max(0, row - 1)
    elif command == "DOWN":
        row = min(last_row, row + 1)
    return min(item_count - 1, row * columns + col)


def _modern_frame(stdscr, section):
    """Sky/Fire-inspired dark shell with a bright, high-contrast accent."""
    height, width = stdscr.getmaxyx()
    stdscr.erase()
    _modern_add(stdscr, 0, 2, "PiTV", curses.color_pair(8) | curses.A_BOLD)
    _modern_add(stdscr, 0, 8, "YOUR TV. YOUR WAY.", curses.color_pair(11) | curses.A_DIM)
    _modern_add(stdscr, 0, max(2, width - 14), "INTERFACE 2", curses.color_pair(12) | curses.A_BOLD)
    for label, x, key in [("HOME", 2, "HOME"), ("SCREENSAVERS", 11, "SCREENS"), ("GAMES", 27, "GAMES")]:
        attr = curses.color_pair(9) | curses.A_BOLD if section == key else curses.color_pair(10) | curses.A_BOLD
        _modern_add(stdscr, 2, x, label, attr)
    _modern_add(stdscr, 3, 2, "-" * max(1, width - 4), curses.color_pair(10) | curses.A_DIM)
    return height, width


def _modern_draw_grid(stdscr, items, selected_idx, section, columns=4,
                      top=9, footer="ARROWS: MOVE    SELECT: OPEN    BACK: RETURN"):
    """Draw a scrollable tile grid. Actions remain in the existing state machine."""
    height, width = _modern_frame(stdscr, section)
    if not items:
        _modern_add(stdscr, 5, 2, "Nothing here yet.", curses.color_pair(11))
        return

    selected_idx = max(0, min(int(selected_idx), len(items) - 1))
    selected = items[selected_idx]
    _modern_add(stdscr, 4, 2, ("FEATURED  /  " + selected[0]).upper(),
                curses.color_pair(9) | curses.A_BOLD)
    _modern_add(stdscr, 5, 2, selected[2], curses.color_pair(11))
    _modern_add(stdscr, 7, 2, "YOUR COLLECTION", curses.color_pair(12) | curses.A_BOLD)
    _modern_add(stdscr, 7, max(2, width - 31), "USE THE ARROWS TO BROWSE", curses.color_pair(10) | curses.A_DIM)

    columns = _modern_columns(width, columns)
    margin, gap = 2, 2
    card_width = max(10, (width - margin * 2 - gap * (columns - 1)) // columns)
    footer_y = height - (LOG_PANEL_LINES + 2 if log_visible else 1)
    available_rows = max(1, footer_y - top)
    rows_visible = max(1, available_rows // 5)
    total_rows = (len(items) + columns - 1) // columns
    selected_row = selected_idx // columns
    first_row = max(0, min(total_rows - rows_visible, selected_row - rows_visible // 2))
    last_row = min(total_rows, first_row + rows_visible)

    for row in range(first_row, last_row):
        for col in range(columns):
            idx = row * columns + col
            if idx >= len(items):
                break
            y = top + (row - first_row) * 5
            x = margin + col * (card_width + gap)
            if y + 3 >= footer_y:
                continue
            title, tag, _description = items[idx]
            inner = max(1, card_width - 4)
            border = "+" + "-" * max(1, card_width - 2) + "+"
            label_line = "| " + str(title)[:inner].ljust(inner) + " |"
            tag_line = "| " + str(tag)[:inner].ljust(inner) + " |"
            if idx == selected_idx:
                edge_attr = curses.color_pair(8) | curses.A_BOLD
                text_attr = curses.color_pair(9) | curses.A_BOLD
            else:
                edge_attr = curses.color_pair(10) | curses.A_DIM
                text_attr = curses.color_pair(11)
            _modern_add(stdscr, y, x, border, edge_attr)
            _modern_add(stdscr, y + 1, x, label_line, text_attr)
            _modern_add(stdscr, y + 2, x, tag_line,
                        text_attr if idx == selected_idx else curses.color_pair(12) | curses.A_DIM)
            _modern_add(stdscr, y + 3, x, border, edge_attr)

    if first_row > 0:
        _modern_add(stdscr, top - 1, max(2, width - 14), "UP FOR MORE", curses.color_pair(12) | curses.A_DIM)
    if last_row < total_rows:
        _modern_add(stdscr, min(footer_y - 1, top + rows_visible * 5 - 1),
                    max(2, width - 17), "DOWN FOR MORE", curses.color_pair(12) | curses.A_DIM)
    _modern_add(stdscr, footer_y, 2, footer, curses.color_pair(11) | curses.A_DIM)


def _modern_draw_player_count(stdscr, count, max_count):
    height, width = _modern_frame(stdscr, "GAMES")
    _modern_add(stdscr, 4, 2, "IMPOSTER  /  NUMBER OF PLAYERS", curses.color_pair(9) | curses.A_BOLD)
    _modern_add(stdscr, 6, 2, "Choose how many people are joining the party game.", curses.color_pair(11))
    _modern_add(stdscr, max(8, height // 2 - 3), max(2, width // 2 - 4),
                f"<  {count}  >", curses.color_pair(9) | curses.A_BOLD)
    nums = "   ".join(f"[{n}]" if n == count else str(n) for n in range(3, max_count + 1))
    _modern_add(stdscr, max(10, height // 2), max(2, (width - len(nums)) // 2),
                nums, curses.color_pair(12) | curses.A_BOLD)
    _modern_add(stdscr, height - 2, 2,
                "UP: ADD PLAYER    DOWN: REMOVE PLAYER    SELECT: CONTINUE    BACK: CANCEL",
                curses.color_pair(11) | curses.A_DIM)


def _modern_draw_keypad(stdscr, game_name, entered, error, is_lock=False):
    height, width = _modern_frame(stdscr, "GAMES")
    title = "SYSTEM LOCKED" if is_lock else "PLAYER ACCESS"
    attr = curses.color_pair(1) | curses.A_BOLD if is_lock else curses.color_pair(9) | curses.A_BOLD
    _modern_add(stdscr, 4, 2, title, attr)
    _modern_add(stdscr, 5, 2, "ENTER EMERGENCY CODE" if is_lock else ("UNLOCK  /  " + str(game_name)), curses.color_pair(11))
    masked = " ".join("*" if i < len(entered) and entered[i] != "_" else "_" for i in range(6))
    _modern_add(stdscr, 7, max(2, (width - len(masked) - 5) // 2),
                "PIN   " + masked, curses.color_pair(9) | curses.A_BOLD)
    if error:
        _modern_add(stdscr, 8, max(2, (width - len(error)) // 2), error, curses.color_pair(1) | curses.A_BOLD)

    card_width = max(8, min(14, (width - 8) // 3))
    grid_width = card_width * 3 + 4
    start_x = max(2, (width - grid_width) // 2)
    start_y = 9
    for row, keys in enumerate(KEYPAD_LAYOUT):
        y = start_y + row * 3
        for col, key in enumerate(keys):
            x = start_x + col * (card_width + 2)
            if y + 2 >= height - 2:
                continue
            edge = "+" + "-" * (card_width - 2) + "+"
            label = "| " + str(key).center(card_width - 4) + " |"
            chosen = row == keypad_row and col == keypad_col
            edge_attr = curses.color_pair(8) | curses.A_BOLD if chosen else curses.color_pair(10)
            label_attr = curses.color_pair(9) | curses.A_BOLD if chosen else curses.color_pair(11)
            _modern_add(stdscr, y, x, edge, edge_attr)
            _modern_add(stdscr, y + 1, x, label, label_attr)
            _modern_add(stdscr, y + 2, x, edge, edge_attr)

    hint = "ARROWS: MOVE    SELECT: ENTER    BACK: DELETE / RETURN"
    if is_lock:
        hint = "ENTER THE EMERGENCY CODE TO UNLOCK THE SYSTEM"
    _modern_add(stdscr, height - 2, 2, hint, curses.color_pair(11) | curses.A_DIM)


def draw_ttt_mode(stdscr):
    items = [
        ("1 PLAYER", "VS COMPUTER", "Play against the built-in computer opponent."),
        ("2 PLAYER", "LOCAL MULTIPLAYER", "Take turns on the same screen."),
    ]
    _modern_draw_grid(stdscr, items, ttt_sel, "GAMES", columns=2,
                      footer="LEFT / RIGHT: CHOOSE    SELECT: CONFIRM    BACK: RETURN")



def _draw_card_list(stdscr, items, selected_idx, title, subtitle, color):
    max_y, max_x = stdscr.getmaxyx()
    rule = "="*min(len(title)+6, max_x-4)
    try:
        stdscr.addstr(1, max(0,(max_x-len(rule))//2),  rule,  color|curses.A_BOLD)
        stdscr.addstr(2, max(0,(max_x-len(title))//2), title, curses.color_pair(4)|curses.A_BOLD)
        stdscr.addstr(3, max(0,(max_x-len(rule))//2),  rule,  color|curses.A_BOLD)
        if subtitle:
            stdscr.addstr(4, 3, subtitle, curses.color_pair(3)|curses.A_DIM)
    except curses.error:
        pass

    bx = 3
    bw = min(60, max_x-6)
    top_y = 6
    guard = max_y - _LOG_GUARD if log_visible else max_y - 2
    available = max(4, guard - top_y)

    # The list can be longer than the screen (lots of games), so window it
    # around the selection: the highlighted card is 4 rows tall, others 2.
    def item_h(i):
        return 4 if i == selected_idx else 2

    start = end = selected_idx
    used  = item_h(selected_idx)
    i = selected_idx - 1                       # grow upward
    while i >= 0 and used + item_h(i) <= available:
        used += item_h(i); start = i; i -= 1
    i = selected_idx + 1                        # grow downward
    while i < len(items) and used + item_h(i) <= available:
        used += item_h(i); end = i; i += 1
    i = start - 1                               # fill any remaining space up top
    while i >= 0 and used + item_h(i) <= available:
        used += item_h(i); start = i; i -= 1

    # "more above / below" hints so it's clear the list scrolls.
    if start > 0:
        try:
            stdscr.addstr(5, bx + 7, "^ more ^", curses.color_pair(3) | curses.A_DIM)
        except curses.error:
            pass

    y = top_y
    for idx in range(start, end + 1):
        label = items[idx]
        if idx == selected_idx:
            top = "+"  + "-"*(bw-2) + "+"
            mid = ("|  >>  " + label).ljust(bw-1) + "|"
            bot = "+"  + "-"*(bw-2) + "+"
            try:
                stdscr.addstr(y,   bx, top, color|curses.A_BOLD)
                stdscr.addstr(y+1, bx, mid, curses.color_pair(4)|curses.A_BOLD|curses.A_REVERSE)
                stdscr.addstr(y+2, bx, bot, color|curses.A_BOLD)
            except curses.error:
                pass
            y += 4
        else:
            try:
                stdscr.addstr(y, bx+7, label, curses.color_pair(3)|curses.A_BOLD)
            except curses.error:
                pass
            y += 2

    if end < len(items) - 1 and y < guard:
        try:
            stdscr.addstr(y, bx + 7, "v more v", curses.color_pair(3) | curses.A_DIM)
        except curses.error:
            pass


def draw_main_menu(stdscr, sel):
    if UI_VERSION == "2":
        _modern_draw_grid(stdscr, MODERN_HOME_ITEMS, sel, "HOME", columns=4)
        return
    _draw_card_list(
        stdscr, [label for label,_,_ in ART_OPTIONS], sel,
        title    = "PI DISPLAY CONTROLLER",
        subtitle = "  Remote/Controller: navigate    SSH: screen remote on    Log: Shift+F, 6",
        color    = curses.color_pair(2),
    )


def draw_games_menu(stdscr, sel):
    def badge(key, is2p):
        tags = (["FREE"] if key in FREE_GAMES else ["LOCK"])
        if is2p: tags.append("2P")
        # SNAKE is built-in (no external binary), so it's never "N/A".
        if key not in ("SNAKE", "TICTACTOE", "IMPOSTER") and not resolve_binary(GAME_KEYS.get(key, [key])[0]):
            tags.append("N/A")
        return "  [" + "/".join(tags) + "]"

    labels = [label + badge(key, is2p) for label,_,key,is2p in GAME_OPTIONS]
    if UI_VERSION == "2":
        modern_items = []
        for label, _cmd, key, is2p in GAME_OPTIONS:
            if key not in ("SNAKE", "TICTACTOE", "IMPOSTER") and not resolve_binary(GAME_KEYS.get(key, [key])[0]):
                tag = "NOT INSTALLED"
            elif key == "IMPOSTER":
                tag = "PARTY GAME"
            elif is2p:
                tag = "2P / PIN"
            else:
                tag = "PIN REQUIRED"
            modern_items.append((label, tag, GAME_DESCRIPTIONS.get(key, "Open this PiTV game.")))
        _modern_draw_grid(stdscr, modern_items, sel, "GAMES", columns=4,
                          footer="ARROWS: BROWSE    SELECT: OPEN    BACK: HOME")
        return
    _draw_card_list(
        stdscr, labels, sel,
        title    = "GAMES LIBRARY",
        subtitle = "  A/Right=select   B/Left=back   [N/A]=install it (see below)",
        color    = curses.color_pair(5),
    )


def draw_imposter_count(stdscr, count, max_count):
    """A single-value selector; Up adds one player and Down removes one."""
    if UI_VERSION == "2":
        _modern_draw_player_count(stdscr, count, max_count)
        return
    h, w = stdscr.getmaxyx()
    stdscr.erase()
    _imposter_center(stdscr, 2, "IMPOSTER — NUMBER OF PLAYERS",
                     curses.color_pair(5) | curses.A_BOLD)
    _imposter_center(stdscr, max(4, h // 2 - 3), "PLAYERS",
                     curses.color_pair(3))
    _imposter_center(stdscr, h // 2 - 1, str(count),
                     curses.color_pair(2) | curses.A_BOLD)
    _imposter_center(stdscr, h // 2 + 1, "UP: +1 player",
                     curses.color_pair(3) | curses.A_BOLD)
    _imposter_center(stdscr, h // 2 + 2, "DOWN: -1 player",
                     curses.color_pair(3) | curses.A_BOLD)
    _imposter_center(stdscr, h // 2 + 4, f"Available PINs: {max_count} players maximum",
                     curses.color_pair(3) | curses.A_DIM)
    _imposter_center(stdscr, h - 2, "SELECT: confirm    BACK: cancel",
                     curses.color_pair(3) | curses.A_DIM)
    stdscr.refresh()


def draw_duration_menu(stdscr, art_label, sel):
    if UI_VERSION == "2":
        items = [
            ("INDEFINITE", "NO TIME LIMIT", "Keep running until you leave the screen."),
            ("30 SECONDS", "QUICK SESSION", "Return automatically after half a minute."),
            ("1 MINUTE", "SHORT SESSION", "Return automatically after one minute."),
            ("5 MINUTES", "LONG SESSION", "Return automatically after five minutes."),
        ]
        _modern_draw_grid(stdscr, items, sel, "SCREENS", columns=4,
                          footer="LEFT / RIGHT: CHOOSE    SELECT: START    BACK: HOME")
        return
    _draw_card_list(
        stdscr, [label for label,_ in DURATION_OPTIONS], sel,
        title    = f"DURATION: {art_label}",
        subtitle = None,
        color    = curses.color_pair(1),
    )


def draw_hardlock(stdscr):
    """Full-screen lockdown block. Cleared only by
    `screen unlock authorise <emergency code>` over SSH."""
    max_y, max_x = stdscr.getmaxyx()
    stdscr.erase()
    lines = [
        "SYSTEM LOCKED DOWN",
        "",
        "Too many failed unlock attempts.",
        "The TV is being held off.",
        "",
        "An administrator must run this over SSH:",
        "screen unlock authorise <emergency code>",
    ]
    start = max(0, (max_y - len(lines)) // 2)
    for i, ln in enumerate(lines):
        attr = curses.color_pair(1) | (curses.A_BOLD if i == 0 else 0)
        try:
            stdscr.addstr(start + i, max(0, (max_x - len(ln)) // 2), ln, attr)
        except curses.error:
            pass


def draw_pair_overlay(stdscr):
    """The big 'here is the code' panel, drawn over whatever else is on screen
    for PAIR_SHOW_SECS. Deliberately unmissable from across a room."""
    code = pair_code()
    if not code:
        return
    max_y, max_x = stdscr.getmaxyx()
    left = time.time()
    left = max(0, int(_pair_load().get("show_until", 0) - left))
    lines = [
        "CONNECTION PASSWORD",
        "",
        "  ".join(code),
        "",
        "Type this into the PiTV guest page",
        f"It disappears in {left}s and changes every {PAIR_ROTATE // 60} minutes",
    ]
    top = max(0, (max_y - len(lines) - 2) // 2)
    width = min(max_x - 2, max(len(x) for x in lines) + 8)
    x0 = max(0, (max_x - width) // 2)
    for i in range(len(lines) + 2):
        try:
            stdscr.addstr(top + i - 1, x0, " " * width, curses.A_REVERSE)
        except curses.error:
            pass
    for i, ln in enumerate(lines):
        attr = curses.A_REVERSE | (curses.A_BOLD if i in (0, 2) else curses.A_DIM)
        try:
            stdscr.addstr(top + i, max(0, (max_x - len(ln)) // 2), ln, attr)
        except curses.error:
            pass


def draw_keypad(stdscr, game_name, entered, error, is_lock=False):
    """On-screen numpad. D-pad/joystick move, A enters, B deletes/back."""
    global keypad_row, keypad_col, lock_entered
    if UI_VERSION == "2":
        _modern_draw_keypad(stdscr, game_name, entered, error, is_lock=is_lock)
        return
    max_y, max_x = stdscr.getmaxyx()
    stdscr.erase()

    title = "SYSTEM LOCKED — ENTER EMERGENCY CODE" if is_lock else f"ENTER PIN: {game_name}"
    color = curses.color_pair(1) if is_lock else curses.color_pair(5)
    try:
        stdscr.addstr(1, max(0,(max_x-len(title))//2), title, color|curses.A_BOLD)
    except curses.error:
        pass

    disp = " ".join("_" if d == "_" else "*" for d in entered.ljust(6, "_"))
    try:
        stdscr.addstr(3, max(0,(max_x-len(disp))//2), disp, curses.color_pair(4)|curses.A_BOLD)
    except curses.error:
        pass

    if error:
        try:
            stdscr.addstr(4, max(0,(max_x-len(error))//2), error, curses.color_pair(1)|curses.A_BOLD)
        except curses.error:
            pass

    cw   = 8
    gx   = max(0, (max_x - 3*cw) // 2)
    gy   = 6
    for r, row in enumerate(KEYPAD_LAYOUT):
        for c, key in enumerate(row):
            sel   = (r == keypad_row and c == keypad_col)
            cell  = f"[{key:^4}]"
            attr  = (curses.color_pair(2)|curses.A_BOLD|curses.A_REVERSE
                     if sel else curses.color_pair(3))
            try:
                stdscr.addstr(gy + r*2, gx + c*cw, cell, attr)
            except curses.error:
                pass

    hint = "Enter your player PIN"
    if is_lock:
        hint = "Enter emergency code to unlock system"
    controls = "Remote: arrows/Select/Back   Pad: D-pad/A/B"
    try:
        stdscr.addstr(gy+9,  max(0,(max_x-len(hint))//2),     hint,     curses.color_pair(3)|curses.A_DIM)
        stdscr.addstr(gy+10, max(0,(max_x-len(controls))//2), controls, curses.color_pair(3)|curses.A_DIM)
    except curses.error:
        pass


# ─────────────────────────────────────────────────────────────────────
# KEYPAD HELPERS
# ─────────────────────────────────────────────────────────────────────

def keypad_press(key: str, target: str) -> tuple[str, bool]:
    """Process one key press on the numpad. Returns (new_entered, should_verify)."""
    global keypad_entered, lock_entered
    buf = lock_entered if target == "LOCK" else keypad_entered

    if key == "DEL":
        buf = buf[:-1]
    elif key == "OK":
        if target == "LOCK": lock_entered = buf
        else: keypad_entered = buf
        return buf, True
    elif key.isdigit():
        if len(buf) < 6:
            buf += key
        if len(buf) == 6:
            if target == "LOCK": lock_entered = buf
            else: keypad_entered = buf
            return buf, True

    if target == "LOCK": lock_entered = buf
    else: keypad_entered = buf
    return buf, False


# ─────────────────────────────────────────────────────────────────────
# MAIN ENGINE
# ─────────────────────────────────────────────────────────────────────


def _handle_entered_game_pin(stdscr, entered: str) -> None:
    global current_view, keypad_entered, keypad_error, keypad_row, keypad_col
    global otp_fail_count, system_locked
    global ttt_stage, ttt_p1, imposter_pin_stage, imposter_players, imposter_target_count

    who=verify_pin(entered)
    if pending_game_key=="IMPOSTER":
        if who=="Emergency":
            keypad_error,keypad_entered="EMERGENCY PIN CANNOT JOIN",""
            return
        if who and who in imposter_players:
            keypad_error,keypad_entered="PIN ALREADY USED",""
            return
        if who:
            imposter_players.append(who);otp_fail_count=0
            if len(imposter_players)<imposter_target_count:
                imposter_pin_stage+=1;keypad_entered=keypad_error=""
                keypad_row=keypad_col=0
                _publish_pin_entry_state()
                log(f"Imposter setup: accepted PIN for player {imposter_pin_stage-1}")
                return
            current_view="GAMES_MENU";_publish_pin_entry_state()
            _record_recent_game("IMPOSTER")
            run_imposter(stdscr,list(imposter_players))
            current_view="GAMES_MENU"
            return
    if who:
        otp_fail_count=0
        two_player=((pending_game_key=="TICTACTOE" and ttt_mode=="2P")
                    or (pending_game_key!="TICTACTOE" and pending_game_2p))
        if two_player and ttt_stage==1:
            ttt_p1,ttt_stage=who,2
            keypad_entered=keypad_error=""
            _publish_pin_entry_state()
            log(f"{pending_game_key} P1: {who}")
            show_message(stdscr,["",f"Welcome {who}!","Player 2 — enter your PIN"],color_pair=2,duration=1.5)
            return
        log(f"{pending_game_key} unlocked by {who}")
        if pending_game_cmd:set_highscore_name(pending_game_cmd[0],who)
        current_view="GAMES_MENU";_publish_pin_entry_state()
        if two_player:
            log(f"{pending_game_key} 2P: {ttt_p1} vs {who}")
            show_message(stdscr,["",f"{ttt_p1} & {who} — go!"],color_pair=2,duration=1.5)
        else:show_message(stdscr,["",f"Welcome {who}!"],color_pair=2,duration=1.5)
        if pending_game_key=="SNAKE":run_snake(stdscr)
        elif pending_game_key=="TICTACTOE":run_noughts(stdscr,vs_computer=(ttt_mode=="1P"))
        else:run_game(stdscr,pending_game_cmd)
        current_view="GAMES_MENU"
        return
    otp_fail_count+=1
    remaining=OTP_MAX_FAILS-otp_fail_count
    if otp_fail_count>=OTP_MAX_FAILS:
        log("Max failures — system locked")
        system_locked=True;_save_lock_state();current_view="LOCKED"
    else:
        keypad_error=f"WRONG PIN — {remaining} attempt(s) left"
        keypad_entered=""




def _activate_game_selection(stdscr):
    global current_view, pending_game_key, pending_game_cmd, pending_game_2p
    global imposter_count_options, imposter_count_selected
    global imposter_pin_stage, imposter_players, keypad_entered, keypad_error
    global ttt_sel, ttt_stage, ttt_p1

    _label, game_cmd, game_key, is2p = GAME_OPTIONS[selected_game_idx]
    pending_game_key = game_key
    pending_game_cmd = game_cmd
    pending_game_2p = is2p
    if game_key == "IMPOSTER":
        pins = load_pins()
        emergency = pitv_secrets.emergency_code()
        codes = {str(code) for code in pins.values()
                 if str(code).isdigit() and len(str(code)) == 6
                 and not hmac.compare_digest(str(code), emergency)}
        max_players = min(8, len(codes))
        if max_players < 3:
            show_message(stdscr, [
                "IMPOSTER NEEDS 3+ PLAYERS",
                "Assign unique six-digit PINs first.",
                "Use: screen pin assign <name> <pin>",
            ], color_pair=1, duration=3.0)
            current_view = "GAMES_MENU"
        else:
            imposter_count_options = list(range(3, max_players + 1))
            imposter_count_selected = 0
            current_view = "IMPOSTER_COUNT"
    elif game_key == "TICTACTOE":
        ttt_sel = 0
        current_view = "TTT_MODE"
    else:
        ttt_stage = 1
        ttt_p1 = ""
        keypad_entered = keypad_error = ""
        current_view = "KEYPAD"



def _launch_home_game_key(stdscr, game_key):
    """Route carousel/history launches through the normal PIN-protected path."""
    global selected_game_idx, current_view, home_focus
    key = str(game_key or "").strip().upper()
    index = next((i for i, option in enumerate(GAME_OPTIONS) if option[2] == key), None)
    if index is None:
        _settings_set_message("That game is no longer available.")
        return
    if key not in ("SNAKE", "TICTACTOE", "IMPOSTER"):
        commands = GAME_KEYS.get(key, [])
        if not commands or not resolve_binary(commands[0]):
            selected_game_idx = index
            current_view = "GAMES_MENU"
            _settings_set_message("That game is not installed. Open Games for installation details.")
            return
    selected_game_idx = index
    home_focus = "carousel"
    _activate_game_selection(stdscr)


def _launch_home_carousel_game(stdscr):
    """Launch the focused carousel title, preserving normal PIN requirements."""
    if not GRAPHIC_UI_AVAILABLE or pitv_tvui is None:
        return
    games = _available_carousel_games()
    if not games:
        _settings_set_message("No carousel games are available. Install a supported game first.")
        return
    index = pitv_tvui.carousel_index()
    index = max(0, min(int(index), len(games) - 1))
    _launch_home_game_key(stdscr, games[index][1])



def _reset_graphic_ui_cache():
    """Make the image UI redraw after a blocking console app uses the framebuffer."""
    if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
        try:
            pitv_tvui.reset_cache()
        except Exception:
            pass



CAROUSEL_PRIORITY_KEYS = ("TETRIS", "INVADERS", "IMPOSTER", "2048")


def _available_carousel_games():
    """Return a stable, research-informed short list containing only launchable games."""
    by_key = {
        key: (label, key, GAME_DESCRIPTIONS.get(key, ""))
        for label, _cmd, key, _two_player in GAME_OPTIONS
    }
    available = []
    for key in CAROUSEL_PRIORITY_KEYS:
        item = by_key.get(key)
        if item is None:
            continue
        if key in ("IMPOSTER", "SNAKE", "TICTACTOE"):
            available.append(item)
            continue
        commands = GAME_KEYS.get(key, [])
        if commands and resolve_binary(commands[0]):
            available.append(item)
    return available


def _recent_game_items():
    """Return up to six saved, unique and currently launchable recent games."""
    try:
        raw = pitv_state.read_value("RECENT_GAMES", [])
    except Exception:
        raw = []
    if not isinstance(raw, list):
        return []
    by_key = {
        key: (label, key, GAME_DESCRIPTIONS.get(key, ""))
        for label, _cmd, key, _two_player in GAME_OPTIONS
    }
    items = []
    seen = set()
    for value in raw:
        key = str(value).strip().upper()
        if not key or key in seen or key not in by_key:
            continue
        if key not in ("IMPOSTER", "SNAKE", "TICTACTOE"):
            commands = GAME_KEYS.get(key, [])
            if not commands or not resolve_binary(commands[0]):
                continue
        items.append(by_key[key])
        seen.add(key)
        if len(items) >= 6:
            break
    return items


def _record_recent_game(game_key):
    """Persist the newest successful game launch without ever adding duplicates."""
    key = str(game_key or "").strip().upper()
    valid = {item[2] for item in GAME_OPTIONS}
    if not key or key not in valid:
        return
    try:
        raw = pitv_state.read_value("RECENT_GAMES", [])
        history = [str(x).strip().upper() for x in raw] if isinstance(raw, list) else []
        # Repair old or malformed histories as we write: preserve only the
        # first/newest instance of each valid game, after the newly launched key.
        seen = {key}
        unique_history = []
        for item in history:
            if item in valid and item not in seen:
                unique_history.append(item)
                seen.add(item)
                if len(unique_history) >= 11:
                    break
        pitv_state.write_value("RECENT_GAMES", [key] + unique_history)
    except Exception as exc:
        log(f"Could not save Recently Played history: {type(exc).__name__}")


def _settings_set_message(message, seconds=18.0):
    """Keep transient output on screen only; never write message contents to logs."""
    global settings_message, settings_message_until
    settings_message = str(message or "")[:180]
    settings_message_until = time.monotonic() + max(1.0, float(seconds))


def _settings_read_flag(path, default=False):
    try:
        with open(path, "r", encoding="ascii") as handle:
            value = handle.read().strip().lower()
        return value == "on"
    except OSError:
        return bool(default)


def _settings_pin_records():
    emergency = pitv_secrets.emergency_code()
    records = []
    try:
        permanent = pitv_state.load_section("PLAYER_PINS", {})
    except Exception:
        permanent = {}
    if isinstance(permanent, dict):
        for name, pin in permanent.items():
            if str(pin) != emergency:
                records.append({"name": str(name), "temporary": False})
    seen = {record["name"] for record in records}
    try:
        for record in pitv_pins.temporary_records():
            name = str(record.get("name", ""))
            if name and name not in seen:
                records.append({"name": name, "temporary": True,
                                "expires_at": record.get("expires_at")})
    except Exception:
        pass
    return sorted(records, key=lambda item: item["name"].casefold())


def _settings_guest_names():
    try:
        data = pitv_state.load_section("GUEST_ACCOUNTS", {})
        guests = data.get("guests", {}) if isinstance(data, dict) else {}
        return sorted((str(name) for name in guests), key=str.casefold) if isinstance(guests, dict) else []
    except Exception:
        return []


def _settings_controller_status():
    """Return a cached, user-friendly view of active evdev gamepads."""
    global settings_controller_cache_at, settings_controller_cache
    if not EVDEV_OK:
        return "INPUT SUPPORT MISSING"
    now = time.monotonic()
    if now - settings_controller_cache_at < 3.0:
        names = list(settings_controller_cache)
    else:
        names = []
        exclude = ("imu", "motion", "sensor", "accel", "gyro", "hdmi", "audio", "sound")
        include = ("controller", "gamepad", "joystick", "joypad", "xbox",
                   "playstation", "dualshock", "dualsense", "8bitdo", "pro controller")
        try:
            for device_path in evdev.list_devices():
                try:
                    device = evdev.InputDevice(device_path)
                    name = str(device.name or "Gamepad").strip()
                    lower = name.casefold()
                    likely = (not any(token in lower for token in exclude)
                              and any(token in lower for token in include))
                    if not likely:
                        caps = device.capabilities()
                        btns = {code for code in caps.get(ecodes.EV_KEY, [])
                                if isinstance(code, int) and code >= 304}
                        likely = (not any(token in lower for token in exclude)
                                  and ecodes.EV_ABS in caps and ecodes.EV_KEY in caps
                                  and len(btns) >= 4)
                    if likely and name not in names:
                        names.append(name)
                    device.close()
                except Exception:
                    continue
        except Exception:
            pass
        settings_controller_cache = names[:5]
        settings_controller_cache_at = now
        names = list(settings_controller_cache)
    return f"{len(names)} connected" if names else "NONE CONNECTED"


def _settings_guest_mode():
    return _settings_read_flag(GUEST_MODE_FILE, False)


def _settings_guest_locked():
    return _settings_read_flag("/tmp/pitv-guest-lock", False)


def _settings_maintenance_status():
    """Read the non-secret progress record written by the maintenance helper."""
    try:
        with open("/tmp/pitv-maintenance-status.json", "r", encoding="utf-8") as handle:
            data = json.load(handle)
        status = str(data.get("status", "idle")).lower()
        updated = int(data.get("updated_at", 0) or 0)
        if time.time() - updated > 24 * 3600:
            return {"status": "idle", "message": "No recent maintenance task"}
        if status not in {"queued", "running", "complete", "up-to-date", "failed"}:
            status = "idle"
        return {"status": status, "message": str(data.get("message", ""))[:180],
                "branch": str(data.get("branch", ""))}
    except (OSError, ValueError, TypeError):
        return {"status": "idle", "message": "No maintenance task this boot"}


def _settings_complete_authorisation():
    """Keep the published default code from authorising administrative actions."""
    global settings_authorized_until, settings_auth_entered, settings_page
    global settings_selected, current_view
    settings_authorized_until = time.monotonic() + 300.0
    settings_auth_entered = ""
    if pitv_secrets.is_default_emergency_code():
        settings_page = "SYSTEM"
        settings_selected = 6  # Change admin code
        current_view = "SETTINGS"
        _settings_set_message(
            "Set a private admin code before using protected Settings."
        )
    else:
        settings_page = settings_pending_page
        settings_selected = 0
        current_view = "SETTINGS"
        _settings_set_message("Authorised for five minutes.")


def _settings_current_items():
    """Build the visible menu dynamically from real device state."""
    page = settings_page
    if page == "ROOT":
        return [
            ("Home Screen", "", "Carousel and Recently Played preferences", "PAGE", "HOME_SCREEN"),
            ("Controllers", "", "Scan and pair Bluetooth gamepads", "PAGE", "CONTROLLERS"),
            ("Player PINs", "", "Add, rename, change or remove game PINs", "PAGE", "PINS"),
            ("Guest Access", "", "Guest Mode, accounts and sessions", "PAGE", "GUESTS"),
            ("System & Updates", "", "Version, updates, restart and reboot", "PAGE", "SYSTEM"),
            ("Logs", "", "Recent diagnostic output", "PAGE", "LOGS"),
            ("Back to Home", "", "Return to the PiTV home screen", "BACK_HOME"),
        ]
    if page == "HOME_SCREEN":
        try:
            autoplay = bool(pitv_state.read_value("CAROUSEL_AUTOPLAY", True))
        except Exception:
            autoplay = True
        try:
            interval = int(pitv_state.read_value("CAROUSEL_INTERVAL", 8))
        except Exception:
            interval = 8
        return [
            ("Carousel autoplay", "ON" if autoplay else "OFF",
             "Automatically advance the game carousel", "TOGGLE_CAROUSEL"),
            ("Carousel interval", f"{interval}s",
             "Cycle through 5, 8, 12 and 20 seconds", "CYCLE_CAROUSEL_INTERVAL"),
            ("Clear Recently Played", "", "Remove the saved game history", "CONFIRM_CLEAR_RECENTS"),
            ("Back", "", "Return to Settings", "BACK"),
        ]
    if page == "CONTROLLERS":
        items = [
            ("Controller status", _settings_controller_status(),
             "Shows gamepads currently exposed to Linux input", "BT_STATUS"),
            ("Scan for controllers", "", "Search nearby Bluetooth devices for 15 seconds", "BT_SCAN"),
        ]
        for device in settings_bt_devices[:8]:
            name, address = str(device[0]), str(device[1])
            items.append((name, "PAIR", f"Pair and connect {address}", "BT_PAIR", address))
        items.append(("Back", "", "Return to Settings", "BACK"))
        return items
    if page == "PINS":
        items = [
            ("Add player PIN", "", "Create a permanent six-digit game PIN", "PIN_ADD"),
        ]
        for record in _settings_pin_records():
            name = record["name"]
            items.append((name, "24H" if record.get("temporary") else "PIN",
                          "Manage this player's game access", "PIN_OPEN", name))
        items.append(("Back", "", "Return to Settings", "BACK"))
        return items
    if page == "PIN_DETAIL":
        if settings_selected_temporary:
            return [
                ("Remove temporary PIN", "", "Revoke this 24-hour PIN immediately", "CONFIRM_PIN_REMOVE"),
                ("Back", "", "Return to the PIN list", "BACK"),
            ]
        return [
            ("Change PIN", "", "Assign a new, unique six-digit PIN", "PIN_CHANGE"),
            ("Rename player", "", "Keep the existing PIN under a new name", "PIN_RENAME"),
            ("Remove PIN", "", "Revoke this player's game access", "CONFIRM_PIN_REMOVE"),
            ("Back", "", "Return to the PIN list", "BACK"),
        ]
    if page == "GUESTS":
        return [
            ("Guest Mode", "ON" if _settings_guest_mode() else "OFF",
             "Allow or block all guest sign-ins", "TOGGLE_GUEST_MODE"),
            ("Guest controls", "LOCKED" if _settings_guest_locked() else "UNLOCKED",
             "Pause or resume controls for signed-in guests", "TOGGLE_GUEST_LOCK"),
            ("Create guest", "", "Create an account with a one-time displayed password", "GUEST_ADD"),
            ("Remove a guest", "", "Choose an account to remove", "PAGE", "GUEST_REMOVE"),
            ("Sign out all guests", "", "Invalidate all guest sessions immediately", "CONFIRM_GUEST_KICK"),
            ("Back", "", "Return to Settings", "BACK"),
        ]
    if page == "GUEST_REMOVE":
        names = _settings_guest_names()
        items = [(name, "REMOVE", "Select to confirm guest removal", "GUEST_REMOVE_ONE", name)
                 for name in names]
        items.append(("Back", "", "Return to Guest Access", "BACK"))
        return items
    if page == "SYSTEM":
        maintenance = _settings_maintenance_status()
        return [
            ("Installed version", VERSION, "Version of the currently running menu", "SHOW_VERSION"),
            ("Maintenance status", str(maintenance.get("status", "idle")).upper(),
             str(maintenance.get("message", "No maintenance task this boot")), "MAINT_STATUS"),
            (f"Update {_settings_update_branch()}", "", f"Back up settings and update from {_settings_update_branch()}", "CONFIRM_UPDATE_EXPERIMENTAL"),
            ("Update stable / main", "", "Back up settings and update from main", "CONFIRM_UPDATE_STABLE"),
            ("Restart PiTV menu", "", "Restart only the menu service", "CONFIRM_RESTART_MENU"),
            ("Reboot Raspberry Pi", "", "Restart the entire device", "CONFIRM_REBOOT"),
            ("Change admin code", "", "Replace the six-digit Settings authorisation code", "CHANGE_EMERGENCY_CODE"),
            ("Complete shutdown", "", "Turn off the TV, wait 10 seconds, then power off the Raspberry Pi", "CONFIRM_COMPLETE_SHUTDOWN"),
            ("Back", "", "Return to Settings", "BACK"),
        ]
    if page == "LOGS":
        return [
            ("View recent logs", "", "Scroll through redacted diagnostic messages", "LOG_VIEW"),
            ("Refresh logs", "", "Reload the current log file", "LOG_REFRESH"),
            ("Clear logs", "", "Erase the PiTV diagnostic log", "CONFIRM_LOG_CLEAR"),
            ("Back", "", "Return to Settings", "BACK"),
        ]
    if page == "CONFIRM":
        return [
            ("Cancel", "", "Leave the operation unchanged", "CONFIRM_CANCEL"),
            ("Confirm", "", settings_confirm_label or "Proceed with this operation", "CONFIRM_DO"),
        ]
    return [("Back", "", "Return to Settings", "BACK")]


_SETTINGS_PROTECTED_PAGES = {"CONTROLLERS", "PINS", "PIN_DETAIL", "GUESTS",
                             "GUEST_REMOVE", "SYSTEM"}


def _settings_open_page(page):
    global current_view, settings_page, settings_selected
    global settings_pending_page, settings_auth_entered, settings_key_row, settings_key_col
    page = str(page)
    if page in _SETTINGS_PROTECTED_PAGES and time.monotonic() >= settings_authorized_until:
        settings_pending_page = page
        settings_auth_entered = ""
        settings_key_row = settings_key_col = 0
        _settings_set_message("")
        current_view = "SETTINGS_AUTH"
        return
    settings_page = page
    settings_selected = 0
    settings_key_row = settings_key_col = 0
    current_view = "SETTINGS_LOG" if page == "LOGS_VIEW" else ("SETTINGS_CONFIRM" if page == "CONFIRM" else "SETTINGS")
    if page == "LOGS_VIEW":
        _settings_refresh_logs()


def _settings_refresh_logs():
    global settings_log_lines, settings_log_scroll
    lines = []
    try:
        with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as handle:
            lines.extend(handle.readlines()[-90:])
    except OSError:
        pass
    try:
        with open("/tmp/pitv-settings-maintenance.log", "r",
                  encoding="utf-8", errors="replace") as handle:
            lines.extend(handle.readlines()[-30:])
    except OSError:
        pass
    safe = []
    for raw_line in lines:
        line = raw_line.rstrip()
        if re.search(r"\b(password|secret|token|NFC link|PIN:\s*\d{6}|emergency code)\b",
                     line, flags=re.IGNORECASE):
            line = re.sub(r"\b(password|secret|token|NFC link|PIN:\s*\d{6}|emergency code)\b",
                          "[redacted]", line, flags=re.IGNORECASE)
        safe.append(line)
    settings_log_lines = safe
    settings_log_scroll = max(0, len(safe)-18)


def _settings_update_branch():
    """The development branch updates follow: HOMEBRIDGE when the checkout is on
    it, else experimental, so an update never silently swaps the Homebridge UI."""
    try:
        with open(os.path.expanduser("~/PiTV/.git/HEAD"), encoding="utf-8") as handle:
            if handle.read().strip() == "ref: refs/heads/HOMEBRIDGE":
                return "HOMEBRIDGE"
    except OSError:
        pass
    return "experimental"


def _settings_start_maintenance(action, branch=None):
    """Request a fixed, whitelisted maintenance action through PiTV's root helper."""
    if action == "update" and branch in ("experimental", "main", "HOMEBRIDGE"):
        args = ["update", branch]
        label = f"Update from {branch}"
    elif action == "restart-menu":
        args = ["restart-menu"]
        label = "PiTV menu restart"
    elif action == "reboot":
        args = ["reboot"]
        label = "Raspberry Pi reboot"
    elif action == "complete-shutdown":
        args = ["complete-shutdown"]
        label = "Complete shutdown"
    else:
        _settings_set_message("Unsupported maintenance operation.")
        return False

    def worker():
        command = ["/usr/bin/sudo", "-n", "/usr/local/sbin/pitv-maintenance"] + args
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            _settings_set_message(
                f"{label} could not start: {type(exc).__name__}. Run deploy.sh to install maintenance support."
            )
            log(f"Settings maintenance launch failed: {type(exc).__name__}")
            return
        if result.returncode:
            _settings_set_message(
                "Maintenance request failed. Check Settings → Logs or deploy the latest experimental branch."
            )
            log(f"Settings maintenance request failed ({action}, exit {result.returncode}).")
            return
        _settings_set_message(f"{label} queued. See Maintenance status for progress.", 20)
        log(f"Settings requested {label}.")
    return _settings_start_task(label, worker)


def _settings_start_task(label, worker):
    """Run slow system actions away from the input and framebuffer loops."""
    global settings_busy
    with settings_task_lock:
        if settings_busy:
            _settings_set_message(f"Busy: {settings_busy}. Please wait.")
            return False
        settings_busy = str(label)

    def run():
        global settings_busy
        try:
            worker()
        except Exception as exc:
            _settings_set_message(f"{label} failed: {type(exc).__name__}: {exc}")
        finally:
            with settings_task_lock:
                settings_busy = ""
    threading.Thread(target=run, name="pitv-settings-task", daemon=True).start()
    return True


def _settings_run_pin_command(args, operation, reveal_pin=False):
    def worker():
        command = ["/usr/bin/python3", "/opt/pitv/pin-admin.py"] + list(args)
        proc = subprocess.run(command, capture_output=True, text=True, timeout=12, check=False)
        if proc.returncode:
            message = (proc.stderr or proc.stdout or "PIN operation failed").strip().splitlines()
            _settings_set_message((message[-1] if message else "PIN operation failed")[:160])
            return
        if reveal_pin:
            match = re.search(r":\s*(\d{6})\s*$", proc.stdout.strip())
            if match:
                _settings_set_message(f"{operation}. New PIN: {match.group(1)}. Make a note of it.", 35)
            else:
                _settings_set_message(operation, 18)
        else:
            _settings_set_message(operation, 18)
        log(f"Settings: {operation}")
    return _settings_start_task(operation, worker)


def _settings_run_guest_command(args, operation, reveal_password=""):
    def worker():
        proc = subprocess.run(
            ["/usr/bin/python3", "/opt/pitv/guest-admin.py"] + list(args),
            capture_output=True, text=True, timeout=20, check=False
        )
        if proc.returncode:
            message = (proc.stderr or proc.stdout or "Guest operation failed").strip().splitlines()
            _settings_set_message((message[-1] if message else "Guest operation failed")[:160])
            return
        if reveal_password:
            _settings_set_message(f"{operation}. One-time password: {reveal_password}", 35)
        else:
            _settings_set_message(operation, 18)
        log(f"Settings: {operation}")
    return _settings_start_task(operation, worker)


def _settings_set_guest_mode(enabled):
    state = "on" if enabled else "off"
    try:
        with open(GUEST_MODE_FILE, "w", encoding="ascii") as handle:
            handle.write(state)
        if not enabled:
            pair_clear()
            _clear_web_keyboard_lease(owner_admin=False)
        log(f"Guest mode -> {state} (on-TV Settings)")
        _settings_set_message(f"Guest Mode is {state.upper()}.")
    except OSError as exc:
        _settings_set_message(f"Could not change Guest Mode: {exc}")


def _settings_begin_text_input(prompt, mode, context):
    global current_view, settings_input_prompt, settings_input_mode, settings_input_lowercase
    global settings_input_context, settings_input_return_page, settings_text
    global settings_key_row, settings_key_col
    settings_input_prompt = str(prompt)
    settings_input_mode = str(mode)
    settings_input_lowercase = False
    settings_input_context = str(context)
    settings_input_return_page = settings_page
    settings_text = ""
    settings_key_row = settings_key_col = 0
    _settings_set_message("")
    current_view = "SETTINGS_INPUT"


def _settings_begin_confirmation(action, label):
    global current_view, settings_page, settings_selected
    global settings_confirm_action, settings_confirm_label, settings_confirm_return_page
    settings_confirm_action = str(action)
    settings_confirm_label = str(label)
    settings_confirm_return_page = settings_page
    settings_page = "CONFIRM"
    settings_selected = 0
    current_view = "SETTINGS_CONFIRM"


def _settings_home():
    global current_view, home_focus, home_nav_selected
    current_view = "MENU"
    home_focus = "carousel"
    home_nav_selected = 0
    _settings_set_message("")


def _settings_submit_input():
    global settings_page, settings_selected_name, current_view, settings_authorized_until
    global settings_input_context, settings_text, settings_auth_entered, settings_pending_page
    global settings_key_row, settings_key_col
    value = settings_text.strip()
    context = settings_input_context
    if (settings_input_return_page in _SETTINGS_PROTECTED_PAGES
            and time.monotonic() >= settings_authorized_until):
        # Drop any typed PIN/password when the authorisation window expires.
        settings_text = ""
        settings_input_context = ""
        settings_auth_entered = ""
        settings_key_row = settings_key_col = 0
        _settings_open_page(settings_input_return_page)
        _settings_set_message("Authorisation expired. Re-enter the admin code, then re-enter the details.")
        return
    if context in ("PIN_ADD", "PIN_RENAME", "GUEST_ADD") and not value:
        _settings_set_message("Enter a non-empty name.")
        return
    if context in ("PIN_ADD", "PIN_RENAME", "GUEST_ADD") and len(value) > 40:
        _settings_set_message("Names must be no longer than 40 characters.")
        return
    if context == "PIN_ADD":
        existing_names = {record["name"].casefold() for record in _settings_pin_records()}
        if value.casefold() in existing_names:
            _settings_set_message("A player PIN already exists for that name.")
            return
        current_view = "SETTINGS"
        settings_page = "PINS"
        settings_selected = 0
        _settings_run_pin_command(["assign", value], f"Created PIN for {value}", reveal_pin=True)
    elif context == "PIN_RENAME":
        old = settings_selected_name
        existing_names = {record["name"].casefold() for record in _settings_pin_records()
                           if record["name"].casefold() != old.casefold()}
        if value.casefold() == old.casefold():
            _settings_set_message("The name has not changed.")
            return
        if value.casefold() in existing_names:
            _settings_set_message("Another player already has that name.")
            return
        current_view = "SETTINGS"
        settings_page = "PIN_DETAIL"
        settings_selected = 0
        _settings_run_pin_command(["rename", old, value], f"Renamed {old} to {value}")
        settings_selected_name = value
    elif context == "PIN_CHANGE":
        if not (len(value) == 6 and value.isdigit()):
            _settings_set_message("PINs must be exactly six digits.")
            return
        name = settings_selected_name
        current_view = "SETTINGS"
        settings_page = "PIN_DETAIL"
        settings_selected = 0
        _settings_run_pin_command(["assign", name, "custom", value], f"Changed PIN for {name}")
    elif context == "GUEST_ADD":
        if any(name.casefold() == value.casefold() for name in _settings_guest_names()):
            _settings_set_message("That guest already exists. Choose a different name.")
            return
        if any(record["name"].casefold() == value.casefold() for record in _settings_pin_records()):
            _settings_set_message("That name already has a player PIN. Choose a different name.")
            return
        password = secrets.token_urlsafe(9)
        current_view = "SETTINGS"
        settings_page = "GUESTS"
        settings_selected = 0
        _settings_run_guest_command(["password", "set", value, password],
                                    f"Created guest {value}", reveal_password=password)
    elif context == "EMERGENCY_CODE_CHANGE":
        if not (len(value) == 6 and value.isdigit()):
            _settings_set_message("The admin code must be exactly six digits.")
            return
        existing = pitv_pins.all_pin_records()
        clash_record = next((record for record in existing if str(record.get("pin", "")) == value), None)
        clash = clash_record.get("name") if clash_record else None
        if clash:
            _settings_set_message(f"That code is already {clash}'s player PIN.")
            return
        if pitv_secrets.set_emergency_code(value):
            log("Settings: emergency/admin code changed")
            settings_page = "SYSTEM"
            current_view = "SETTINGS"
            settings_selected = 0
            settings_authorized_until = 0.0
            _settings_set_message("Admin code changed. Re-enter it to manage protected settings.")
        else:
            _settings_set_message("Could not save the admin code.")
    else:
        _settings_set_message("Unknown input action.")
        return
    # Clear submitted credentials from the shared render state once the
    # operation has been accepted; validation failures above keep the input
    # intact so the user can correct it.
    settings_text = ""
    settings_input_context = ""
    if context != "EMERGENCY_CODE_CHANGE":
        _settings_set_message("")


def _settings_refresh_bluetooth():
    global settings_bt_devices
    if not shutil.which("bluetoothctl"):
        _settings_set_message("Bluetooth tools unavailable. Deploy update with BlueZ installed.")
        return
    def worker():
        log_path = "/tmp/pitv-settings-bluetooth.log"
        proc = None
        try:
            with open(log_path, "w", encoding="utf-8") as output:
                proc = subprocess.Popen(
                    ["bluetoothctl"], stdin=subprocess.PIPE, stdout=output,
                    stderr=subprocess.STDOUT, text=True, start_new_session=True
                )
                proc.stdin.write("power on\nagent NoInputNoOutput\ndefault-agent\nscan on\n")
                proc.stdin.flush()
                time.sleep(15)
                proc.stdin.write("devices\nscan off\nquit\n")
                proc.stdin.flush()
                proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
                    raise RuntimeError("Bluetooth scan process did not exit cleanly.")
            proc2 = subprocess.run(["bluetoothctl", "devices"], capture_output=True,
                                   text=True, timeout=5, check=False)
            output_text = ""
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
                    output_text = handle.read()
            except OSError:
                pass
            device_text = (proc2.stdout or "") + "\n" + output_text
            found = {}
            for line in device_text.splitlines():
                match = re.match(r"\s*Device\s+([0-9A-Fa-f:]{17})\s+(.+?)\s*$", line)
                if not match:
                    continue
                address, name = match.group(1).upper(), match.group(2).strip()
                if not name or name.lower() in ("unknown", "none"):
                    continue
                if re.search(r"(controller|gamepad|joystick|joypad|xbox|playstation|dualshock|dualsense|8bitdo|wireless controller|joy.con)", name, re.I):
                    found[address] = (name, address)
            global settings_message
            settings_bt_devices = sorted(found.values(), key=lambda pair: pair[0].casefold())[:8]
            _settings_set_message(
                f"Bluetooth scan complete: {len(settings_bt_devices)} likely controller(s) found."
                if settings_bt_devices else
                "No likely controllers found. Put the controller in pairing mode and scan again."
            )
            log(f"Settings: Bluetooth scan complete ({len(settings_bt_devices)} likely controllers)")
        except Exception as exc:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            settings_bt_devices = []
            _settings_set_message(f"Bluetooth scan failed: {type(exc).__name__}: {exc}")
    return _settings_start_task("Bluetooth scan", worker)


def _settings_pair_bluetooth(address):
    address = str(address).upper()
    if not re.fullmatch(r"[0-9A-F]{2}(?::[0-9A-F]{2}){5}", address):
        _settings_set_message("Invalid Bluetooth address.")
        return False
    def worker():
        # Pair/trust/connect are BlueZ's supported control operations. The
        # whole sequence runs off the menu loop and is never logged verbatim.
        proc = subprocess.run(
            ["bluetoothctl"],
            input=f"power on\nagent NoInputNoOutput\ndefault-agent\npair {address}\ntrust {address}\nconnect {address}\nquit\n",
            capture_output=True, text=True, timeout=35, check=False
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if re.search(r"Pairing successful|AlreadyExists|already paired", out, re.I) and re.search(r"Connection successful|Connected: yes|already connected", out, re.I):
            _settings_set_message("Controller paired and connected. If it does not respond, scan again.")
            log("Settings: Bluetooth controller paired and connected")
            _controller_scan_event.set()
        elif "Connected: yes" in out:
            _settings_set_message("Controller connected. Input listener will rescan.")
            _controller_scan_event.set()
        else:
            _settings_set_message("Pairing did not complete. Put the controller in pairing mode and retry.")
            log("Settings: Bluetooth pair/connect did not confirm success")
    return _settings_start_task("Pairing controller", worker)


def _settings_execute_confirm():
    global current_view, settings_page, settings_selected, settings_authorized_until
    global settings_pending_page, settings_auth_entered, settings_key_row, settings_key_col
    action = settings_confirm_action
    if (settings_confirm_return_page in _SETTINGS_PROTECTED_PAGES
            and time.monotonic() >= settings_authorized_until):
        settings_pending_page = settings_confirm_return_page
        settings_auth_entered = ""
        settings_key_row = settings_key_col = 0
        settings_page = settings_confirm_return_page
        current_view = "SETTINGS_AUTH"
        _settings_set_message("Authorisation expired. Re-enter the admin code; then review the action again.")
        return
    settings_page = settings_confirm_return_page
    current_view = "SETTINGS_LOG" if settings_page == "LOGS_VIEW" else "SETTINGS"
    if action == "CLEAR_RECENTS":
        pitv_state.write_value("RECENT_GAMES", [])
        _settings_set_message("Recently Played history cleared.")
    elif action == "PIN_REMOVE":
        name = settings_selected_name
        if settings_selected_temporary:
            try:
                removed = pitv_pins.remove_temporary_pin(name)
                _settings_set_message(
                    f"Removed temporary PIN for {name}." if removed
                    else f"No active temporary PIN was found for {name}."
                )
                log("Settings: temporary PIN removal " + ("succeeded" if removed else "found no matching entry"))
            except Exception as exc:
                _settings_set_message(f"Could not remove temporary PIN: {type(exc).__name__}")
        else:
            _settings_run_pin_command(["remove", name], f"Removed PIN for {name}")
        settings_page = "PINS"
        settings_selected = 0
    elif action == "GUEST_REMOVE":
        name = settings_selected_name
        _settings_run_guest_command(["remove", name], f"Removed guest {name}")
        settings_page = "GUESTS"
        settings_selected = 0
    elif action == "GUEST_KICK":
        _settings_run_guest_command(["kick"], "All guest sessions signed out")
    elif action == "LOG_CLEAR":
        log_clear()
        _settings_refresh_logs()
        _settings_set_message("PiTV log cleared.")
    elif action == "UPDATE_EXPERIMENTAL":
        _settings_start_maintenance("update", _settings_update_branch())
    elif action == "UPDATE_STABLE":
        _settings_start_maintenance("update", "main")
    elif action == "RESTART_MENU":
        _settings_start_maintenance("restart-menu")
    elif action == "REBOOT":
        _settings_start_maintenance("reboot")
    elif action == "COMPLETE_SHUTDOWN":
        _settings_start_maintenance("complete-shutdown")
    else:
        _settings_set_message("No operation was performed.")
    settings_authorized_until = max(settings_authorized_until, time.monotonic() + 1.0)


def _settings_select_action(item):
    global current_view, settings_page, settings_selected
    global settings_selected_name, settings_selected_temporary, settings_log_scroll
    global settings_authorized_until, settings_pending_page, settings_auth_entered
    global settings_key_row, settings_key_col
    if not item or len(item) < 4:
        return
    action = str(item[3])
    if (pitv_secrets.is_default_emergency_code()
            and settings_page in _SETTINGS_PROTECTED_PAGES
            and action not in ("CHANGE_EMERGENCY_CODE", "SHOW_VERSION", "MAINT_STATUS", "BACK", "BACK_HOME")):
        settings_page = "SYSTEM"
        settings_selected = 6  # Change admin code
        current_view = "SETTINGS"
        _settings_set_message("Set a private admin code before using protected Settings.")
        return
    if (settings_page in _SETTINGS_PROTECTED_PAGES
            and time.monotonic() >= settings_authorized_until
            and action not in ("BACK", "BACK_HOME")):
        settings_pending_page = settings_page
        settings_auth_entered = ""
        settings_key_row = settings_key_col = 0
        _settings_set_message("Authorisation expired; enter the admin code again.")
        current_view = "SETTINGS_AUTH"
        return
    payload = str(item[4]) if len(item) > 4 else ""
    if action == "PAGE":
        _settings_open_page(payload)
    elif action == "BACK":
        if settings_page == "ROOT":
            _settings_home()
        elif settings_page in ("PIN_DETAIL",):
            _settings_open_page("PINS")
        elif settings_page == "GUEST_REMOVE":
            _settings_open_page("GUESTS")
        elif settings_page == "CONFIRM":
            settings_page = settings_confirm_return_page
            current_view = "SETTINGS"
        elif settings_page == "LOGS_VIEW":
            _settings_open_page("LOGS")
        else:
            _settings_open_page("ROOT")
    elif action == "BACK_HOME":
        _settings_home()
    elif action == "TOGGLE_CAROUSEL":
        current = bool(pitv_state.read_value("CAROUSEL_AUTOPLAY", True))
        pitv_state.write_value("CAROUSEL_AUTOPLAY", not current)
        _settings_set_message(f"Carousel autoplay {'enabled' if not current else 'disabled'}.")
    elif action == "CYCLE_CAROUSEL_INTERVAL":
        values = (5, 8, 12, 20)
        current = int(pitv_state.read_value("CAROUSEL_INTERVAL", 8) or 8)
        try:
            next_value = values[(values.index(current)+1) % len(values)]
        except ValueError:
            next_value = values[0]
        pitv_state.write_value("CAROUSEL_INTERVAL", next_value)
        _settings_set_message(f"Carousel interval set to {next_value} seconds.")
    elif action == "CONFIRM_CLEAR_RECENTS":
        _settings_begin_confirmation("CLEAR_RECENTS", "Clear all Recently Played history?")
    elif action == "BT_SCAN":
        _settings_refresh_bluetooth()
    elif action == "BT_PAIR":
        _settings_pair_bluetooth(payload)
    elif action == "BT_STATUS":
        status = _settings_controller_status()
        _controller_scan_event.set()
        _settings_set_message(f"Detected controllers: {status}. PiTV has been asked to rescan.")
    elif action == "PIN_ADD":
        _settings_begin_text_input("Name for the new player PIN", "text", "PIN_ADD")
    elif action == "PIN_OPEN":
        settings_selected_name = payload
        record = next((x for x in _settings_pin_records() if x["name"] == payload), {})
        settings_selected_temporary = bool(record.get("temporary"))
        _settings_open_page("PIN_DETAIL")
    elif action == "PIN_CHANGE":
        _settings_begin_text_input("Enter a new six-digit PIN", "pin", "PIN_CHANGE")
    elif action == "PIN_RENAME":
        _settings_begin_text_input("Enter the new player name", "text", "PIN_RENAME")
    elif action == "CONFIRM_PIN_REMOVE":
        _settings_begin_confirmation("PIN_REMOVE", f"Remove {settings_selected_name}'s game PIN?")
    elif action == "TOGGLE_GUEST_MODE":
        if time.monotonic() >= settings_authorized_until:
            _settings_open_page("GUESTS")
        else:
            _settings_set_guest_mode(not _settings_guest_mode())
    elif action == "TOGGLE_GUEST_LOCK":
        new_state = "off" if _settings_guest_locked() else "on"
        _settings_run_guest_command(["lock", new_state],
                                    "Guest controls locked" if new_state == "on" else "Guest controls unlocked")
    elif action == "GUEST_ADD":
        _settings_begin_text_input("Name for the new guest account", "text", "GUEST_ADD")
    elif action == "GUEST_REMOVE_ONE":
        settings_selected_name = payload
        _settings_begin_confirmation("GUEST_REMOVE", f"Remove guest account {payload}?")
    elif action == "CONFIRM_GUEST_KICK":
        _settings_begin_confirmation("GUEST_KICK", "Sign out every guest session?")
    elif action == "SHOW_VERSION":
        _settings_set_message(f"PiTV {VERSION}; menu interface V{UI_VERSION}.")
    elif action == "MAINT_STATUS":
        status = _settings_maintenance_status()
        _settings_set_message(
            f"{str(status.get('status', 'idle')).upper()}: {status.get('message', 'No maintenance task this boot')}"
        )
    elif action == "CONFIRM_UPDATE_EXPERIMENTAL":
        _settings_begin_confirmation("UPDATE_EXPERIMENTAL", f"Update from {_settings_update_branch()}? Settings will be backed up.")
    elif action == "CONFIRM_UPDATE_STABLE":
        _settings_begin_confirmation("UPDATE_STABLE", "Update from stable/main? Settings will be backed up.")
    elif action == "CONFIRM_RESTART_MENU":
        _settings_begin_confirmation("RESTART_MENU", "Restart the PiTV menu service?")
    elif action == "CONFIRM_REBOOT":
        _settings_begin_confirmation("REBOOT", "Reboot the Raspberry Pi?")
    elif action == "CONFIRM_COMPLETE_SHUTDOWN":
        _settings_begin_confirmation(
            "COMPLETE_SHUTDOWN",
            "Turn off the TV, then shut down the Raspberry Pi after 10 seconds?"
        )
    elif action == "CHANGE_EMERGENCY_CODE":
        _settings_begin_text_input("Enter the new six-digit admin code", "pin", "EMERGENCY_CODE_CHANGE")
    elif action == "LOG_VIEW":
        _settings_open_page("LOGS_VIEW")
    elif action == "LOG_REFRESH":
        _settings_refresh_logs()
        _settings_set_message("Logs refreshed.")
    elif action == "CONFIRM_LOG_CLEAR":
        _settings_begin_confirmation("LOG_CLEAR", "Permanently clear the current PiTV log?")
    elif action == "CONFIRM_CANCEL":
        settings_page = settings_confirm_return_page
        current_view = "SETTINGS"
    elif action == "CONFIRM_DO":
        _settings_execute_confirm()




def _settings_safe_select(item):
    """Keep device-state or subprocess errors from taking down the menu loop."""
    try:
        _settings_select_action(item)
    except Exception as exc:
        log(f"Settings action failed: {type(exc).__name__}: {exc}")
        _settings_set_message(
            f"Settings action failed ({type(exc).__name__}). Check Logs for details."
        )


def _settings_safe_submit_input():
    """Handle input submission failures without losing or retaining credentials."""
    global settings_text, settings_input_context
    try:
        _settings_submit_input()
    except Exception as exc:
        settings_text = ""
        settings_input_context = ""
        log(f"Settings input submission failed: {type(exc).__name__}: {exc}")
        _settings_set_message(
            f"Settings input failed ({type(exc).__name__}). Check Logs for details."
        )



def _activate_home_selection(stdscr):
    global current_view
    _label, art_type, art_key = ART_OPTIONS[selected_art_idx]
    if art_key == "MUSIC":
        run_music(stdscr)
        _reset_graphic_ui_cache()
        current_view = "MENU"
    elif art_key == "MIRROR":
        run_screen_mirror(stdscr)
        _reset_graphic_ui_cache()
        current_view = "MENU"
    elif art_key == "GAMES":
        current_view = "GAMES_MENU"
    else:
        current_view = "DURATION_SELECT"


def main(stdscr):
    global current_view, selected_art_idx, selected_game_idx, selected_dur_idx
    global home_focus, home_nav_selected, selected_recent_idx
    global settings_page, settings_selected, settings_authorized_until
    global settings_pending_page, settings_auth_entered, settings_key_row, settings_key_col
    global settings_message, settings_message_until, settings_input_prompt
    global settings_input_mode, settings_input_lowercase, settings_input_context, settings_input_return_page, settings_text
    global settings_selected_name, settings_selected_temporary
    global settings_confirm_action, settings_confirm_label, settings_confirm_return_page
    global settings_log_scroll, settings_log_lines
    global imposter_count_options, imposter_count_selected, imposter_target_count
    global imposter_pin_stage, imposter_players
    global active_art_type, art_stop_time, should_clear_screen
    global keypad_row, keypad_col, keypad_entered, keypad_error
    global lock_entered, lock_error
    global pending_game_key, pending_game_cmd, pending_game_2p
    global ttt_sel, ttt_mode, ttt_stage, ttt_p1
    global otp_fail_count, system_locked, log_visible
    global lock_fail_count, hard_locked
    global controller_mode, fake_off_active, force_home_requested
    global _GRAPHIC_UI_FAILED, tv_power_sleeping

    # Replace any marker left by a previous process; status must not report
    # a stale sleep state if the menu service has just restarted.
    _set_tv_ui_state("starting", force=True)
    threading.Thread(target=_show_rollback_notice, daemon=True).start()

    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.idlok(False); stdscr.idcok(False)

    curses.start_color(); curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_RED,     curses.COLOR_BLACK)
    curses.init_pair(2, curses.COLOR_GREEN,   curses.COLOR_BLACK)
    curses.init_pair(3, curses.COLOR_CYAN,    curses.COLOR_BLACK)
    curses.init_pair(4, curses.COLOR_WHITE,   curses.COLOR_BLACK)
    curses.init_pair(5, curses.COLOR_MAGENTA, curses.COLOR_BLACK)
    try:
        curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_WHITE)
        curses.init_pair(7, curses.COLOR_WHITE, curses.COLOR_BLACK)
    except curses.error:
        pass
    try:
        # Dark-console palette with a bright blue selected tile. Version 1
        # retains its existing palette and renderer.
        curses.init_pair(8, curses.COLOR_CYAN, curses.COLOR_BLUE)
        curses.init_pair(9, curses.COLOR_WHITE, curses.COLOR_BLUE)
        curses.init_pair(10, curses.COLOR_CYAN, -1)
        curses.init_pair(11, curses.COLOR_WHITE, -1)
        curses.init_pair(12, curses.COLOR_YELLOW, -1)
    except curses.error:
        pass

    # Version 2 starts on a clean framebuffer. Warm first-use fonts, icons,
    # shortcut artwork and carousel sizes before showing the first frame; if
    # V2 is unavailable, stay blank and retry it instead of showing curses UI.
    if UI_VERSION == "2":
        try:
            pitv_framebuffer.clear_framebuffer()
        except Exception as exc:
            log(f"Could not clear framebuffer before V2 startup: {type(exc).__name__}: {exc}")
        if _ensure_v2_renderer():
            try:
                warm_home_items = [
                    (label, key, MODERN_HOME_ITEMS[index][2])
                    for index, (label, _cmd, key) in enumerate(ART_OPTIONS)
                ]
                warm_started = time.monotonic()
                warm_stats = pitv_tvui.warm_render_cache(
                    home_items=warm_home_items,
                    carousel_games=_available_carousel_games(),
                    recent_games=_recent_game_items(),
                )
                log(
                    "V2 startup artwork warm-up {:.2f}s "
                    "(carousel {}, recent {})".format(
                        time.monotonic() - warm_started,
                        warm_stats.get("carousel_games", 0),
                        warm_stats.get("recent_games", 0),
                    )
                )
            except Exception as exc:
                log(f"V2 startup warm-up failed; renderer will retry normally: {type(exc).__name__}: {exc}")
        else:
            _wait_for_v2_renderer()

    frame       = 0
    last_view   = None

    # W-then-3 log toggle state
    last_key_char = ""
    last_key_time = 0.0

    while True:
        paused = _announcement_checkpoint()
        if paused and art_stop_time:
            art_stop_time += paused
        # Follow the TV's real CEC power state. Keep this process alive so it
        # can detect the next physical-remote or network power-on event; only
        # suspend PiTV's foreground activity/rendering, never Linux itself.
        if tv_power_state == "off":
            if not tv_power_sleeping:
                tv_power_sleeping = True
                current_view = "MENU"
                fake_off_active = False
                force_home_requested = False
                active_art_type = None
                art_stop_time = None
                input_queue.clear()
                _reset_graphic_ui_cache()
                try:
                    if UI_VERSION == "2":
                        pitv_framebuffer.clear_framebuffer()
                    else:
                        stdscr.erase()
                        stdscr.refresh()
                except Exception as exc:
                    log(f"TV-off display clear failed: {type(exc).__name__}: {exc}")
                last_view = None
                _set_tv_ui_state("sleeping")
                log("TV is in standby; PiTV interface sleeping. Raspberry Pi and wake controls remain on.")
            if UI_VERSION != "2" or _ensure_v2_renderer():
                _mark_menu_ready()        # nothing to draw until the TV is on
            # A slow idle loop avoids drawing animated frames while the TV is off.
            time.sleep(1.0)
            continue

        if tv_power_sleeping:
            tv_power_sleeping = False
            current_view = "MENU"
            fake_off_active = False
            force_home_requested = False
            active_art_type = None
            art_stop_time = None
            input_queue.clear()
            _reset_graphic_ui_cache()
            last_view = None
            _set_tv_ui_state("active")
            log("TV is on; PiTV interface resumed.")
        elif tv_power_state == "on" and tv_ui_state != "active":
            # Startup can begin with the TV already on, before a sleep transition.
            _set_tv_ui_state("active")

        if settings_message and settings_message_until and time.monotonic() >= settings_message_until:
            settings_message = ""
            settings_message_until = 0.0
        if fake_off_active and not hard_locked and not system_locked:
            current_view = "FAKE_OFF"

        # ── View transition ──────────────────────────────────────────
        if current_view != last_view:
            if (current_view != "MENU" and UI_VERSION == "2"
                    and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None):
                try:
                    pitv_tvui.suspend_carousel()
                except Exception as _carousel_stop_exc:
                    log(f"Carousel suspension failed: {type(_carousel_stop_exc).__name__}")
            if current_view == "ART_RUNNING":
                _clear_screensaver_background()
            stdscr.clear()
            reset_renderer_state()
            # A console-based screensaver or game may have overwritten the
            # framebuffer directly. Force the image UI to repaint even when
            # the menu state itself has not changed since the previous visit.
            if UI_VERSION == "2" and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
                try:
                    pitv_tvui.reset_cache()
                except Exception:
                    pass
            should_clear_screen = True

            # A code keypad needs raw D-pad/stick navigation; everything else
            # in the main loop uses normal menu navigation. (The blocking game
            # runners set their own mode while they're on screen.)
            controller_mode = "KEYPAD" if current_view in ("KEYPAD", "LOCKED") else "MENU"

            if current_view in ("KEYPAD",):
                keypad_row = keypad_col = 0
                keypad_entered = keypad_error = ""

            if current_view == "LOCKED":
                keypad_row = keypad_col = 0
                lock_entered = lock_error = ""

            log(f"View: {current_view}")
            last_view = current_view

        max_y, max_x = stdscr.getmaxyx()

        # ── Keyboard input ───────────────────────────────────────────
        try:
            ch = stdscr.getch()
            now = time.time()
            if ch > 0:
                # Log toggle: press Shift+F (capital F) then 6, within 1 second
                if ch == ord("F"):
                    last_key_char = "F"; last_key_time = now
                elif ch == ord("6") and last_key_char == "F" and (now-last_key_time) < 1.0:
                    log_visible = not log_visible
                    log(f"Log {'shown' if log_visible else 'hidden'}")
                    last_key_char = ""
                else:
                    last_key_char = ""

                if ch == curses.KEY_UP:              input_queue.append("UP")
                elif ch == curses.KEY_DOWN:          input_queue.append("DOWN")
                elif ch == curses.KEY_LEFT:          input_queue.append("LEFT")
                elif ch == curses.KEY_RIGHT:         input_queue.append("RIGHT")
                elif ch in (10, 13, curses.KEY_ENTER): input_queue.append("SELECT")
                elif ch in (27, ord("q")):           input_queue.append("BACK")
        except curses.error:
            pass

        # ── Process input queue ──────────────────────────────────────
        while input_queue:
            cmd = input_queue.pop(0)

            # ── Hard lockdown: ignore all input; only `screen unlock
            # authorise <code>` (over the FIFO) can clear it. ──
            if hard_locked:
                current_view = "HARDLOCK"
                continue

            # ── System locked: only unlock keypad works ──────────────
            if system_locked:
                if current_view != "LOCKED":
                    current_view = "LOCKED"
                if cmd == "UP":
                    keypad_row = (keypad_row-1) % len(KEYPAD_LAYOUT)
                elif cmd == "DOWN":
                    keypad_row = (keypad_row+1) % len(KEYPAD_LAYOUT)
                elif cmd == "LEFT":
                    keypad_col = (keypad_col-1) % 3
                elif cmd == "RIGHT":
                    keypad_col = (keypad_col+1) % 3
                elif cmd == "BACK":
                    # B deletes the last digit; there's no "leaving" a lockout.
                    if lock_entered:
                        lock_entered, _ = keypad_press("DEL", "LOCK")
                        lock_error = ""
                elif cmd == "SELECT":
                    key = KEYPAD_LAYOUT[keypad_row][keypad_col]
                    entered, verify = keypad_press(key, "LOCK")
                    if verify:
                        # A lockout is cleared ONLY by the emergency code —
                        # not by an ordinary player PIN.
                        if pitv_secrets.check_emergency_code(entered):
                            system_locked = False
                            otp_fail_count = lock_fail_count = 0
                            _save_lock_state()
                            log("System unlocked via emergency code")
                            current_view = "MENU"
                        else:
                            lock_error   = "WRONG CODE"
                            lock_entered = ""
                            lock_fail_count += 1
                            # 3 failed unlock attempts → full lockdown.
                            if lock_fail_count >= OTP_MAX_FAILS:
                                _start_hardlock()
                                current_view = "HARDLOCK"
                # All other commands (HOME, CLEAR, etc.) are ignored while locked
                continue

            if fake_off_active and cmd == "BACK":
                fake_off_active = False
                current_view = "MENU"
                input_queue.clear()
                break

            # A valid phone PIN press passes through unchanged to the keypad handler,
            # which updates the entered buffer without moving the TV highlight.
            if isinstance(cmd, tuple) and cmd and cmd[0] == "WEB_PIN":
                if (current_view != "KEYPAD"
                        or not _web_pin_token_valid(cmd[1], cmd[2])):
                    continue
            elif _web_pin_claim_active():
                # HomeKit, controller and menu commands cannot race the phone's
                # PIN digits. The claimant controls input exclusively.
                continue

            # ── HOME: return to main menu from anywhere ──────────────
            if cmd == "OPEN_SETTINGS":
                if not hard_locked and not system_locked and controller_mode != "GAME_EXTERNAL":
                    _settings_open_page("ROOT")
                break

            if cmd == "HOME":
                current_view = "MENU"
                home_focus = "carousel"
                break

            if cmd == "CLEAR":
                current_view = "CLEAR"
                break

            if isinstance(cmd, tuple) and cmd[0] == "DIRECT_RUN":
                _, art_key, dur_sec, payload = cmd
                if art_key == "GAME":
                    game_key = payload.strip().upper()
                    if game_key == "SNAKE":
                        run_snake(stdscr)
                    elif game_key == "TICTACTOE":
                        run_noughts(stdscr)
                    else:
                        gc = GAME_KEYS.get(game_key)
                        if gc: run_game(stdscr, gc)
                    current_view = "MENU"
                elif art_key == "MUSIC":
                    run_music(stdscr)
                    current_view = "MENU"
                elif art_key in ("MIRROR", "SCREENMIRROR"):
                    run_screen_mirror(stdscr)
                    current_view = "MENU"
                elif art_key == "GAMES":
                    current_view = "GAMES_MENU"
                elif art_key in ("CLOCK","MATRIX"):
                    fn = render_clock_stars if art_key=="CLOCK" else render_matrix
                    active_art_type = fn
                    art_stop_time   = time.time()+dur_sec if dur_sec else None
                    current_view    = "ART_RUNNING"
                elif art_key in EXTERNAL_CMDS:
                    run_external_art(stdscr, EXTERNAL_CMDS[art_key], dur_sec)
                    current_view = "MENU"
                else:
                    current_view = "MENU"
                # Direct-run commands can leave the view name unchanged even
                # though an external app has overwritten the framebuffer.
                _reset_graphic_ui_cache()
                break

            # ── View-specific handling ───────────────────────────────
            if current_view == "MENU":
                if UI_VERSION == "2":
                    if home_focus == "carousel":
                        if cmd == "LEFT":
                            if GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
                                pitv_tvui.request_carousel_step(-1)
                        elif cmd == "RIGHT":
                            if GRAPHIC_UI_AVAILABLE and pitv_tvui is not None:
                                pitv_tvui.request_carousel_step(1)
                        elif cmd == "UP":
                            home_focus = "nav"
                            home_nav_selected = 0
                        elif cmd == "DOWN":
                            home_focus = "shortcuts"
                        elif cmd == "SELECT":
                            _launch_home_carousel_game(stdscr)
                        elif cmd == "BACK":
                            pass
                    elif home_focus == "shortcuts":
                        if cmd == "LEFT":
                            selected_art_idx = (selected_art_idx-1) % len(ART_OPTIONS)
                        elif cmd == "RIGHT":
                            selected_art_idx = (selected_art_idx+1) % len(ART_OPTIONS)
                        elif cmd == "UP":
                            home_focus = "carousel"
                        elif cmd == "DOWN":
                            home_focus = "recent"
                            selected_recent_idx = 0
                        elif cmd == "SELECT":
                            _activate_home_selection(stdscr)
                        elif cmd == "BACK":
                            home_focus = "carousel"
                    elif home_focus == "recent":
                        recent_items = _recent_game_items()
                        if cmd == "LEFT" and recent_items:
                            selected_recent_idx = max(0, selected_recent_idx-1)
                        elif cmd == "RIGHT" and recent_items:
                            selected_recent_idx = min(len(recent_items)-1, selected_recent_idx+1)
                        elif cmd == "UP":
                            home_focus = "shortcuts"
                            # The last shortcut (Games) sits above Recently Played.
                            selected_art_idx = len(ART_OPTIONS) - 1
                        elif cmd == "SELECT" and recent_items:
                            selected_recent_idx = max(
                                0, min(selected_recent_idx, len(recent_items)-1)
                            )
                            _launch_home_game_key(stdscr, recent_items[selected_recent_idx][1])
                        elif cmd == "BACK":
                            home_focus = "shortcuts"
                    elif home_focus == "nav":
                        if cmd == "LEFT":
                            home_nav_selected = (home_nav_selected-1) % 4
                        elif cmd == "RIGHT":
                            home_nav_selected = (home_nav_selected+1) % 4
                        elif cmd == "DOWN":
                            home_focus = "carousel"
                        elif cmd == "SELECT":
                            if home_nav_selected == 0:
                                home_focus = "carousel"
                            elif home_nav_selected == 1:
                                selected_art_idx = 0
                                current_view = "DURATION_SELECT"
                            elif home_nav_selected == 2:
                                current_view = "GAMES_MENU"
                            else:
                                _settings_open_page("ROOT")
                        elif cmd == "BACK":
                            home_focus = "carousel"
                else:
                    if cmd == "UP":
                        selected_art_idx = (selected_art_idx-1) % len(ART_OPTIONS)
                    elif cmd == "DOWN":
                        selected_art_idx = (selected_art_idx+1) % len(ART_OPTIONS)
                    elif cmd in ("SELECT","RIGHT"):
                        _activate_home_selection(stdscr)
                    elif cmd in ("BACK","LEFT"):
                        pass  # already at root

            elif current_view in ("SETTINGS", "SETTINGS_CONFIRM"):
                if cmd == "UP":
                    settings_selected = max(0, settings_selected-1)
                elif cmd == "DOWN":
                    settings_selected = min(len(_settings_current_items())-1, settings_selected+1)
                elif cmd in ("LEFT", "RIGHT") and settings_page == "CONFIRM":
                    settings_selected = 1-settings_selected
                elif cmd == "BACK":
                    items = _settings_current_items()
                    _settings_safe_select(("Back", "", "", "BACK"))
                elif cmd == "SELECT":
                    items = _settings_current_items()
                    if items:
                        settings_selected = max(0, min(settings_selected, len(items)-1))
                        _settings_safe_select(items[settings_selected])

            elif current_view == "SETTINGS_AUTH":
                keypad_layout = [["1","2","3"],["4","5","6"],["7","8","9"],["DEL","0","OK"]]
                if cmd == "UP":
                    settings_key_row = max(0, settings_key_row-1)
                elif cmd == "DOWN":
                    settings_key_row = min(3, settings_key_row+1)
                elif cmd == "LEFT":
                    settings_key_col = max(0, settings_key_col-1)
                elif cmd == "RIGHT":
                    settings_key_col = min(2, settings_key_col+1)
                elif cmd == "BACK":
                    settings_auth_entered = ""
                    _settings_open_page("ROOT")
                elif cmd == "SELECT":
                    key = keypad_layout[settings_key_row][settings_key_col]
                    if key == "DEL":
                        settings_auth_entered = settings_auth_entered[:-1]
                    elif key == "OK":
                        if pitv_secrets.check_emergency_code(settings_auth_entered):
                            _settings_complete_authorisation()
                        else:
                            settings_auth_entered = ""
                            _settings_set_message("Incorrect code. Try again.")
                    elif key.isdigit() and len(settings_auth_entered) < 6:
                        settings_auth_entered += key
                        if len(settings_auth_entered) == 6:
                            if pitv_secrets.check_emergency_code(settings_auth_entered):
                                _settings_complete_authorisation()
                            else:
                                settings_auth_entered = ""
                                _settings_set_message("Incorrect code. Try again.")

            elif current_view == "SETTINGS_INPUT":
                if settings_input_mode in ("pin", "auth_pin"):
                    input_layout = [["1","2","3"],["4","5","6"],["7","8","9"],["DEL","0","OK"]]
                else:
                    input_layout = [
                        list("ABCDEFG"), list("HIJKLMN"), list("OPQRSTU"),
                        ["V","W","X","Y","Z","_","<"],
                        ["0","1","2","3","4","5","6"],
                        ["7","8","9","-",".","CASE","DONE"],
                    ]
                if cmd == "UP":
                    settings_key_row = max(0, settings_key_row-1)
                    settings_key_col = min(settings_key_col, len(input_layout[settings_key_row])-1)
                elif cmd == "DOWN":
                    settings_key_row = min(len(input_layout)-1, settings_key_row+1)
                    settings_key_col = min(settings_key_col, len(input_layout[settings_key_row])-1)
                elif cmd == "LEFT":
                    settings_key_col = max(0, settings_key_col-1)
                elif cmd == "RIGHT":
                    settings_key_col = min(len(input_layout[settings_key_row])-1, settings_key_col+1)
                elif cmd == "BACK":
                    settings_text = ""
                    settings_input_context = ""
                    settings_page = settings_input_return_page
                    current_view = "SETTINGS"
                elif cmd == "SELECT":
                    key = input_layout[settings_key_row][settings_key_col]
                    if key in ("DEL", "<"):
                        settings_text = settings_text[:-1]
                    elif key in ("OK", "DONE"):
                        _settings_safe_submit_input()
                    elif key == "CASE":
                        settings_input_lowercase = not settings_input_lowercase
                    elif key == "_":
                        if len(settings_text) < 40:
                            settings_text += " "
                    elif len(key) == 1 and (key.isalnum() or key in "-.@"):
                        max_length = 6 if settings_input_mode == "pin" else 40
                        if len(settings_text) < max_length:
                            settings_text += key.lower() if settings_input_lowercase and key.isalpha() else key

            elif current_view == "SETTINGS_LOG":
                if cmd == "UP":
                    settings_log_scroll = max(0, settings_log_scroll-1)
                elif cmd == "DOWN":
                    settings_log_scroll = min(max(0, len(settings_log_lines)-18), settings_log_scroll+1)
                elif cmd == "SELECT":
                    _settings_refresh_logs()
                elif cmd == "LEFT":
                    _settings_begin_confirmation("LOG_CLEAR", "Permanently clear the current PiTV log?")
                elif cmd == "BACK":
                    _settings_open_page("LOGS")

            elif current_view == "DURATION_SELECT":
                if UI_VERSION == "2":
                    if cmd in ("LEFT", "UP"):
                        selected_dur_idx = max(0, selected_dur_idx - 1)
                    elif cmd in ("RIGHT", "DOWN"):
                        selected_dur_idx = min(len(DURATION_OPTIONS) - 1, selected_dur_idx + 1)
                    elif cmd == "BACK":
                        current_view = "MENU"
                    elif cmd == "SELECT":
                        _, art_type, art_key = ART_OPTIONS[selected_art_idx]
                        dur_sec = DURATION_OPTIONS[selected_dur_idx][1]
                        if art_key in EXTERNAL_CMDS:
                            run_external_art(stdscr, EXTERNAL_CMDS[art_key], dur_sec)
                            current_view = "MENU"
                        else:
                            active_art_type = art_type
                            art_stop_time = time.time() + dur_sec if dur_sec else None
                            current_view = "ART_RUNNING"
                else:
                    if cmd == "UP":
                        selected_dur_idx = (selected_dur_idx-1) % len(DURATION_OPTIONS)
                    elif cmd == "DOWN":
                        selected_dur_idx = (selected_dur_idx+1) % len(DURATION_OPTIONS)
                    elif cmd in ("BACK","LEFT"):
                        current_view = "MENU"
                    elif cmd in ("SELECT","RIGHT"):
                        _, art_type, art_key = ART_OPTIONS[selected_art_idx]
                        dur_sec = DURATION_OPTIONS[selected_dur_idx][1]
                        if art_key in EXTERNAL_CMDS:
                            run_external_art(stdscr, EXTERNAL_CMDS[art_key], dur_sec)
                            current_view = "MENU"
                        else:
                            active_art_type = art_type
                            art_stop_time = time.time()+dur_sec if dur_sec else None
                            current_view = "ART_RUNNING"

            elif current_view == "IMPOSTER_COUNT":
                if UI_VERSION == "2":
                    if cmd == "UP":
                        imposter_count_selected = min(
                            imposter_count_selected + 1, max(0, len(imposter_count_options) - 1))
                    elif cmd == "DOWN":
                        imposter_count_selected = max(0, imposter_count_selected - 1)
                    elif cmd == "BACK":
                        current_view = "GAMES_MENU"
                    elif cmd == "SELECT":
                        if imposter_count_options:
                            imposter_target_count = imposter_count_options[imposter_count_selected]
                            imposter_pin_stage = 1
                            imposter_players = []
                            keypad_entered = keypad_error = ""
                            keypad_row = keypad_col = 0
                            current_view = "KEYPAD"
                            _imposter_prepare_join_screen(imposter_target_count)
                        else:
                            current_view = "GAMES_MENU"
                else:
                    if cmd == "UP":
                        imposter_count_selected = min(
                            imposter_count_selected + 1,
                            max(0, len(imposter_count_options) - 1))
                    elif cmd == "DOWN":
                        imposter_count_selected = max(0, imposter_count_selected - 1)
                    elif cmd in ("BACK","LEFT"):
                        current_view = "GAMES_MENU"
                    elif cmd in ("SELECT","RIGHT"):
                        if imposter_count_options:
                            imposter_target_count = imposter_count_options[imposter_count_selected]
                            imposter_pin_stage = 1
                            imposter_players = []
                            keypad_entered = keypad_error = ""
                            keypad_row = keypad_col = 0
                            current_view = "KEYPAD"
                            _imposter_prepare_join_screen(imposter_target_count)
                        else:
                            current_view = "GAMES_MENU"

            elif current_view == "GAMES_MENU":
                if UI_VERSION == "2":
                    if cmd in ("UP", "DOWN", "LEFT", "RIGHT"):
                        selected_game_idx = _modern_grid_move(
                            selected_game_idx, cmd, len(GAME_OPTIONS), 5)
                    elif cmd == "BACK":
                        current_view = "MENU"
                    elif cmd == "SELECT":
                        _activate_game_selection(stdscr)
                else:
                    if cmd == "UP":
                        selected_game_idx = (selected_game_idx-1) % len(GAME_OPTIONS)
                    elif cmd == "DOWN":
                        selected_game_idx = (selected_game_idx+1) % len(GAME_OPTIONS)
                    elif cmd in ("BACK","LEFT"):
                        current_view = "MENU"
                    elif cmd in ("SELECT","RIGHT"):
                        _activate_game_selection(stdscr)

            elif current_view == "TTT_MODE":
                if UI_VERSION == "2":
                    if cmd in ("LEFT", "RIGHT"):
                        ttt_sel = _modern_grid_move(ttt_sel, cmd, 2, 2)
                    elif cmd in ("UP", "DOWN"):
                        ttt_sel ^= 1
                    elif cmd == "BACK":
                        current_view = "GAMES_MENU"
                    elif cmd == "SELECT":
                        ttt_mode  = "1P" if ttt_sel == 0 else "2P"
                        ttt_stage = 1
                        ttt_p1    = ""
                        keypad_entered = keypad_error = ""
                        current_view = "KEYPAD"
                else:
                    if cmd in ("UP", "DOWN"):
                        ttt_sel ^= 1
                    elif cmd in ("BACK", "LEFT"):
                        current_view = "GAMES_MENU"
                    elif cmd in ("SELECT", "RIGHT"):
                        ttt_mode  = "1P" if ttt_sel == 0 else "2P"
                        ttt_stage = 1
                        ttt_p1    = ""
                        keypad_entered = keypad_error = ""
                        current_view = "KEYPAD"

            elif current_view == "KEYPAD":
                verify = False
                entered = keypad_entered
                if isinstance(cmd, tuple) and cmd and cmd[0] == "WEB_PIN":
                    # Phone input changes the PIN buffer directly without moving
                    # or flashing the highlighted on-TV keypad selection.
                    if not _web_pin_token_valid(cmd[1], cmd[2]):
                        continue
                    entered, verify = keypad_press(str(cmd[3]).upper(), "GAME")
                    keypad_error = ""
                elif cmd == "UP":
                    keypad_row = (keypad_row-1) % len(KEYPAD_LAYOUT)
                elif cmd == "DOWN":
                    keypad_row = (keypad_row+1) % len(KEYPAD_LAYOUT)
                elif cmd == "LEFT":
                    keypad_col = (keypad_col-1) % 3
                elif cmd == "RIGHT":
                    keypad_col = (keypad_col+1) % 3
                elif cmd == "BACK":
                    if keypad_entered:
                        keypad_entered, _ = keypad_press("DEL", "GAME")
                        keypad_error = ""
                    else:
                        current_view = "GAMES_MENU"
                elif cmd == "SELECT":
                    entered, verify = keypad_press(KEYPAD_LAYOUT[keypad_row][keypad_col], "GAME")
                if verify:
                    _handle_entered_game_pin(stdscr, entered)

            elif current_view in ("ART_RUNNING","CLEAR"):
                if cmd in ("BACK","SELECT","LEFT"):
                    current_view = "MENU"

        # A force-home request may arrive while a blocking game is running.
        # Honour it after the runner returns, even if the game wrapper normally
        # goes back to the Games menu. It never bypasses lockout screens.
        if force_home_requested:
            if not hard_locked and not system_locked:
                current_view = "MENU"
            force_home_requested = False

        # A fake-off request may arrive while a blocking game is running.
        # Reassert it after the runner returns and before rendering.
        if fake_off_active and not hard_locked and not system_locked:
            current_view = "FAKE_OFF"

        # Auto-return from timed art
        if current_view == "ART_RUNNING" and art_stop_time:
            if time.time() >= art_stop_time:
                current_view = "MENU"

        # Keep portal prompts and the phone keypad in sync with this screen.
        _publish_pin_entry_state()

        # ── Render ──────────────────────────────────────────────────
        if UI_VERSION == "2" and (not GRAPHIC_UI_AVAILABLE or pitv_tvui is None):
            _ensure_v2_renderer()

        # V2 is the only menu UI in version 2. Renderer errors must never
        # switch back to the obsolete curses/text menu.
        modern_graphic_mode = (
            UI_VERSION == "2"
            and (
                hard_locked or system_locked
                or current_view in (
                    "MENU", "DURATION_SELECT", "GAMES_MENU", "TTT_MODE",
                    "IMPOSTER_COUNT", "KEYPAD", "LOCKED", "CLEAR", "FAKE_OFF",
                    "SETTINGS", "SETTINGS_AUTH", "SETTINGS_INPUT", "SETTINGS_STATUS",
                    "SETTINGS_LOG", "SETTINGS_CONFIRM"
                )
            )
        )
        graphic_overlay = None

        # The graphic renderer owns all version-2 menu screens. Keep curses
        # input/navigation intact, but do not draw terminal text over the PNG.
        if modern_graphic_mode:
            if current_view != "FAKE_OFF":
                if player_pin_showing():
                    with _pin_display_lock:
                        _graphic_pin = dict(_pin_display_state)
                    _graphic_left = float(_graphic_pin.get("until", 0)) - time.time()
                    if _graphic_left > 0:
                        graphic_overlay = {
                            "type": "player_pin",
                            "name": str(_graphic_pin.get("name", "")),
                            "pin": str(_graphic_pin.get("pin", "")),
                            "seconds": max(1, int(_graphic_left + 0.999)),
                        }
                elif pair_showing():
                    _graphic_pair = _pair_load()
                    _graphic_until = float(_graphic_pair.get("show_until", 0))
                    graphic_overlay = {
                        "type": "pair",
                        "code": pair_code(),
                        "seconds": max(1, int(_graphic_until - time.time() + 0.999)),
                    }
                else:
                    pair_restore_input()
        else:
            if current_view in ("MENU","DURATION_SELECT","GAMES_MENU","CLEAR","FAKE_OFF",
                                 "LOCKED","TTT_MODE","IMPOSTER_COUNT"):
                stdscr.erase()

            if hard_locked:
                draw_hardlock(stdscr)

            elif system_locked or current_view == "LOCKED":
                draw_keypad(stdscr, "", lock_entered, lock_error, is_lock=True)

            elif current_view == "MENU":
                draw_main_menu(stdscr, selected_art_idx)
                draw_log_panel(stdscr)

            elif current_view == "DURATION_SELECT":
                draw_duration_menu(stdscr, ART_OPTIONS[selected_art_idx][0], selected_dur_idx)
                draw_log_panel(stdscr)

            elif current_view == "GAMES_MENU":
                draw_games_menu(stdscr, selected_game_idx)
                draw_log_panel(stdscr)

            elif current_view == "IMPOSTER_COUNT":
                draw_imposter_count(
                    stdscr,
                    imposter_count_options[imposter_count_selected],
                    imposter_count_options[-1],
                )

            elif current_view == "TTT_MODE":
                if UI_VERSION == "2":
                    draw_ttt_mode(stdscr)
                else:
                    _draw_card_list(stdscr, ["1 PLAYER  (vs Computer)", "2 PLAYER"],
                                    ttt_sel, title="NOUGHTS & CROSSES",
                                    subtitle="  A/Right: choose    B/Left: back",
                                    color=curses.color_pair(5))

            elif current_view == "KEYPAD":
                name = GAME_OPTIONS[selected_game_idx][0]
                if pending_game_key == "IMPOSTER":
                    name += f" — PLAYER {imposter_pin_stage}"
                else:
                    _kp_2p = ((pending_game_key == "TICTACTOE" and ttt_mode == "2P")
                              or (pending_game_key != "TICTACTOE" and pending_game_2p))
                    if _kp_2p:
                        name += f" — PLAYER {ttt_stage}"
                draw_keypad(stdscr, name, keypad_entered, keypad_error)

            elif current_view == "ART_RUNNING":
                if should_clear_screen:
                    stdscr.clear(); should_clear_screen = False
                active_art_type(stdscr, frame)

            elif current_view == "CLEAR":
                pass

            # Fake-off must stay completely blank, including temporary PIN and
            # guest connection overlays.
            if current_view != "FAKE_OFF":
                if player_pin_showing():
                    draw_player_pin_overlay(stdscr)
                elif pair_showing():
                    draw_pair_overlay(stdscr)
                else:
                    pair_restore_input()

        # V2 writes directly to /dev/fb0. Refreshing curses here can repaint
        # terminal cells over the graphics and adds needless console I/O.
        if not modern_graphic_mode:
            stdscr.refresh()
            if UI_VERSION != "2":
                _mark_menu_ready()

        if modern_graphic_mode and (not GRAPHIC_UI_AVAILABLE or pitv_tvui is None):
            _wait_for_v2_renderer()

        if (modern_graphic_mode and GRAPHIC_UI_AVAILABLE and pitv_tvui is not None
                and time.monotonic() >= _GRAPHIC_RENDER_RETRY_AFTER):
            try:
                if hard_locked:
                    graphic_view = "LOCKED"
                elif system_locked or current_view == "LOCKED":
                    graphic_view = "KEYPAD"
                else:
                    graphic_view = current_view

                _graphic_home_items = [
                    (label, key, MODERN_HOME_ITEMS[index][2])
                    for index, (label, _cmd, key) in enumerate(ART_OPTIONS)
                ]

                _graphic_games = []
                for _label, _cmd, _key, _is2p in GAME_OPTIONS:
                    _missing = (
                        _key not in ("SNAKE", "TICTACTOE", "IMPOSTER")
                        and not resolve_binary(GAME_KEYS.get(_key, [_key])[0])
                    )
                    _graphic_games.append((
                        _label, _key, "NOT INSTALLED" if _missing else ""
                    ))

                _graphic_keypad_title = ""
                _graphic_keypad_entered = keypad_entered
                _graphic_keypad_error = keypad_error
                _graphic_is_lock = bool(system_locked or current_view == "LOCKED")
                if not _graphic_is_lock:
                    _graphic_keypad_title = GAME_OPTIONS[selected_game_idx][0]
                    if pending_game_key == "IMPOSTER":
                        _graphic_keypad_title += f" — PLAYER {imposter_pin_stage}"
                    else:
                        _graphic_2p = (
                            (pending_game_key == "TICTACTOE" and ttt_mode == "2P")
                            or (pending_game_key != "TICTACTOE" and pending_game_2p)
                        )
                        if _graphic_2p:
                            _graphic_keypad_title += f" — PLAYER {ttt_stage}"
                else:
                    _graphic_keypad_entered = lock_entered
                    _graphic_keypad_error = lock_error

                _graphic_carousel = _available_carousel_games()
                _graphic_recent = _recent_game_items()
                try:
                    _graphic_autoplay = bool(pitv_state.read_value("CAROUSEL_AUTOPLAY", True))
                    _graphic_interval = int(pitv_state.read_value("CAROUSEL_INTERVAL", 8) or 8)
                except Exception:
                    _graphic_autoplay, _graphic_interval = True, 8
                _graphic_settings_items = _settings_current_items()
                _graphic_settings_message = settings_message
                if settings_busy:
                    _graphic_settings_message = f"{settings_busy} in progress..."
                _graphic_settings_label = {
                    "ROOT": "Settings",
                    "HOME_SCREEN": "Settings / Home Screen",
                    "CONTROLLERS": "Settings / Controllers",
                    "PINS": "Settings / Player PINs",
                    "PIN_DETAIL": "Settings / Player PINs / " + settings_selected_name,
                    "GUESTS": "Settings / Guest Access",
                    "GUEST_REMOVE": "Settings / Guest Access / Remove Guest",
                    "SYSTEM": "Settings / System & Updates",
                    "LOGS": "Settings / Logs",
                    "CONFIRM": "Settings / Confirm Action",
                    "LOGS_VIEW": "Settings / Logs / Recent Entries",
                }.get(settings_page, "Settings")
                _graphic_settings_desc = {
                    "ROOT": "Manage PiTV directly with your remote.",
                    "HOME_SCREEN": "Personalise the carousel and game history.",
                    "CONTROLLERS": "Pair a gamepad, then wait for its controls to appear.",
                    "PINS": "PIN values are hidden unless they are newly generated.",
                    "PIN_DETAIL": "Manage " + settings_selected_name + "'s game access.",
                    "GUESTS": "Changes take effect on the existing guest portal.",
                    "GUEST_REMOVE": "Removing an account also removes its associated player PIN.",
                    "SYSTEM": "Sensitive actions require administrator authorisation.",
                    "LOGS": "Log entries are filtered for credential-like text.",
                    "CONFIRM": "Review the operation before proceeding.",
                    "LOGS_VIEW": "Most recent events first; use Up and Down to scroll.",
                }.get(settings_page, "Settings")
                _graphic_state = {
                    "view": graphic_view,
                    "hard_locked": bool(hard_locked),
                    "is_lock": _graphic_is_lock,
                    "selected_art": selected_art_idx,
                    "selected_game": selected_game_idx,
                    "selected_duration": selected_dur_idx,
                    "selected_art_label": ART_OPTIONS[selected_art_idx][0],
                    "selected_art_key": ART_OPTIONS[selected_art_idx][2],
                    "home_items": _graphic_home_items,
                    "games": _graphic_games,
                    "durations": [label.upper() for label, _seconds in DURATION_OPTIONS],
                    "carousel_games": _graphic_carousel,
                    "carousel_index": pitv_tvui.carousel_index() if pitv_tvui is not None else 0,
                    "carousel_revision": pitv_tvui.carousel_revision() if pitv_tvui is not None else 0,
                    "carousel_autoplay": _graphic_autoplay,
                    "carousel_interval": _graphic_interval,
                    "recent_games": _graphic_recent,
                    "home_focus": home_focus,
                    "nav_selected": home_nav_selected,
                    "selected_recent": selected_recent_idx,
                    "settings_path_label": _graphic_settings_label,
                    "settings_description": _graphic_settings_desc,
                    "settings_items": _graphic_settings_items,
                    "settings_selected": settings_selected,
                    "settings_message": _graphic_settings_message,
                    "settings_auth_entered": settings_auth_entered,
                    "settings_key_row": settings_key_row,
                    "settings_key_col": settings_key_col,
                    "settings_input_prompt": settings_input_prompt,
                    "settings_input_mode": settings_input_mode,
                    "settings_input_lowercase": settings_input_lowercase,
                    "settings_text": settings_text,
                    "settings_log_lines": settings_log_lines,
                    "settings_log_scroll": settings_log_scroll,
                    "ttt_selected": ttt_sel,
                    "imposter_counts": list(imposter_count_options),
                    "imposter_count_index": imposter_count_selected,
                    "keypad_title": _graphic_keypad_title,
                    "keypad_entered": _graphic_keypad_entered,
                    "keypad_error": _graphic_keypad_error,
                    "keypad_row": keypad_row,
                    "keypad_col": keypad_col,
                    "overlay": graphic_overlay,
                }
                pitv_tvui.render(_graphic_state, log_fn=log)
                _mark_v2_render_success()
                _mark_menu_ready()
            except Exception as _graphic_render_exc:
                # Do not refresh curses or draw a text menu here. A failed V2
                # frame is cleared to black, and rendering is retried after a
                # short cooldown so startup bugs do not flood the log at 12 Hz.
                _handle_v2_render_error(_graphic_render_exc)

        frame += 1
        time.sleep(0.08)


if __name__ == "__main__":
    curses.wrapper(main)
