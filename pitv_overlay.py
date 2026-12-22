#!/usr/bin/env python3
"""Put a full-screen picture on top of whatever PiTV is showing.

The menu, console games and screensavers draw to /dev/fb0, but SDL games and
Screen Mirror drive the display hardware directly through DRM/KMS, where
nothing written to /dev/fb0 can be seen. So the picture goes on a spare
hardware overlay plane above all of them. Whatever is underneath is never
modified, which is why nothing has to be redrawn afterwards.

Only one program at a time (the "DRM master") may change planes:

* nobody holds the display -> open the card ourselves;
* a game or UxPlay holds it -> duplicate that program's own card descriptor
  with pidfd_getfd(). The kernel permits this for our own child processes.

Without a usable KMS driver the picture is written to /dev/fb0 and the
previous contents are put back afterwards.
"""
from __future__ import annotations

import ctypes
import fcntl
import mmap
import os
from functools import lru_cache
from typing import Callable, Iterable

from PIL import Image, ImageDraw, ImageFont

import pitv_framebuffer

SIZE = (1280, 720)          # scaled to the TV by the display hardware
DRI_DIR = "/dev/dri"
_FONT_NORMAL = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

_SYS_PIDFD_GETFD = 438      # the same number on every Linux architecture
_FORMAT_RGB565 = 0x36314752
_OBJECT_PLANE = 0xEEEEEEEE
_TYPE_OVERLAY = 0

_DROP_MASTER = 0x641F
_GETRESOURCES = 0xC04064A0
_GETCRTC = 0xC06864A1
_GETPROPERTY = 0xC04064AA
_RMFB = 0xC00464AF
_CREATE_DUMB = 0xC02064B2
_MAP_DUMB = 0xC01064B3
_DESTROY_DUMB = 0xC00464B4
_GETPLANERESOURCES = 0xC01064B5
_GETPLANE = 0xC02064B6
_SETPLANE = 0xC03064B7
_ADDFB2 = 0xC06864B8
_OBJ_GETPROPERTIES = 0xC02064B9

_u32, _u64, _i32, _u16 = (ctypes.c_uint32, ctypes.c_uint64,
                          ctypes.c_int32, ctypes.c_uint16)


# Layouts from <drm/drm_mode.h>; test_pitv_announce.py checks their sizes.
class _CardRes(ctypes.Structure):
    _fields_ = [("fb_id_ptr", _u64), ("crtc_id_ptr", _u64),
                ("connector_id_ptr", _u64), ("encoder_id_ptr", _u64),
                ("count_fbs", _u32), ("count_crtcs", _u32),
                ("count_connectors", _u32), ("count_encoders", _u32),
                ("min_width", _u32), ("max_width", _u32),
                ("min_height", _u32), ("max_height", _u32)]


class _ModeInfo(ctypes.Structure):
    _fields_ = [("clock", _u32),
                ("hdisplay", _u16), ("hsync_start", _u16), ("hsync_end", _u16),
                ("htotal", _u16), ("hskew", _u16),
                ("vdisplay", _u16), ("vsync_start", _u16), ("vsync_end", _u16),
                ("vtotal", _u16), ("vscan", _u16),
                ("vrefresh", _u32), ("flags", _u32), ("type", _u32),
                ("name", ctypes.c_char * 32)]


class _Crtc(ctypes.Structure):
    _fields_ = [("set_connectors_ptr", _u64), ("count_connectors", _u32),
                ("crtc_id", _u32), ("fb_id", _u32), ("x", _u32), ("y", _u32),
                ("gamma_size", _u32), ("mode_valid", _u32), ("mode", _ModeInfo)]


class _PlaneRes(ctypes.Structure):
    _fields_ = [("plane_id_ptr", _u64), ("count_planes", _u32)]


class _GetPlane(ctypes.Structure):
    _fields_ = [("plane_id", _u32), ("crtc_id", _u32), ("fb_id", _u32),
                ("possible_crtcs", _u32), ("gamma_size", _u32),
                ("count_format_types", _u32), ("format_type_ptr", _u64)]


class _SetPlane(ctypes.Structure):
    _fields_ = [("plane_id", _u32), ("crtc_id", _u32), ("fb_id", _u32),
                ("flags", _u32), ("crtc_x", _i32), ("crtc_y", _i32),
                ("crtc_w", _u32), ("crtc_h", _u32), ("src_x", _u32),
                ("src_y", _u32), ("src_h", _u32), ("src_w", _u32)]


class _CreateDumb(ctypes.Structure):
    _fields_ = [("height", _u32), ("width", _u32), ("bpp", _u32),
                ("flags", _u32), ("handle", _u32), ("pitch", _u32),
                ("size", _u64)]


class _MapDumb(ctypes.Structure):
    _fields_ = [("handle", _u32), ("pad", _u32), ("offset", _u64)]


class _DestroyDumb(ctypes.Structure):
    _fields_ = [("handle", _u32)]


class _FbCmd2(ctypes.Structure):
    _fields_ = [("fb_id", _u32), ("width", _u32), ("height", _u32),
                ("pixel_format", _u32), ("flags", _u32), ("handles", _u32 * 4),
                ("pitches", _u32 * 4), ("offsets", _u32 * 4),
                ("modifier", _u64 * 4)]


class _ObjProperties(ctypes.Structure):
    _fields_ = [("props_ptr", _u64), ("prop_values_ptr", _u64),
                ("count_props", _u32), ("obj_id", _u32), ("obj_type", _u32)]


class _Property(ctypes.Structure):
    _fields_ = [("values_ptr", _u64), ("enum_blob_ptr", _u64),
                ("prop_id", _u32), ("flags", _u32), ("name", ctypes.c_char * 32),
                ("count_values", _u32), ("count_enum_blobs", _u32)]


class OverlayError(RuntimeError):
    """The picture could not be put on screen."""


# ── the picture ──────────────────────────────────────────────────────
@lru_cache(maxsize=32)
def _font(size: int, bold: bool = True):
    try:
        return ImageFont.truetype(_FONT_BOLD if bold else _FONT_NORMAL, size=size)
    except OSError:
        return ImageFont.load_default()


def _wrap(draw, text: str, font, width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}" if current else word
        if draw.textlength(candidate, font=font) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        # A single word wider than the screen is split rather than cut off.
        while word and draw.textlength(word, font=font) > width:
            cut = len(word)
            while cut > 1 and draw.textlength(word[:cut], font=font) > width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        current = word
    if current:
        lines.append(current)
    return lines


def render_announcement(text: str) -> Image.Image:
    """Draw the announcement as large as it will fit."""
    width, height = SIZE
    image = Image.new("RGB", SIZE, (6, 16, 40))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 14), fill=(64, 156, 255))
    draw.rectangle((0, height - 14, width, height), fill=(64, 156, 255))
    draw.text((width // 2, 84), "ANNOUNCEMENT", font=_font(34),
              fill=(127, 209, 255), anchor="mm")
    top, bottom, usable = 130, height - 96, width - 160
    for size in range(120, 27, -8):
        font = _font(size)
        lines = _wrap(draw, text, font, usable)
        line_height = int(size * 1.25)
        if len(lines) * line_height <= bottom - top:
            break
    y = (top + bottom - len(lines) * line_height) // 2 + line_height // 2
    for line in lines:
        draw.text((width // 2, y), line, font=font, fill=(255, 255, 255), anchor="mm")
        y += line_height
    draw.text((width // 2, height - 52), "Press Back or Home to dismiss",
              font=_font(22, False), fill=(150, 168, 200), anchor="mm")
    return image


# ── DRM helpers ──────────────────────────────────────────────────────
def _array_pointer(array) -> int:
    return ctypes.addressof(array) if len(array) else 0


def _read_ids(fd: int, request: int, struct, pointer: str, count: str) -> list[int]:
    """The usual two-pass DRM query: ask for the count, then fetch the list."""
    fcntl.ioctl(fd, request, struct)
    total = getattr(struct, count)
    array = (_u32 * total)()
    for name, _kind in struct._fields_:
        if name.startswith("count_") and name != count:
            setattr(struct, name, 0)
    setattr(struct, pointer, _array_pointer(array))
    fcntl.ioctl(fd, request, struct)
    return list(array)[:getattr(struct, count)]


def _plane_properties(fd: int, plane_id: int) -> dict[bytes, int]:
    """The plane's properties by name, e.g. its type and stacking position."""
    properties: dict[bytes, int] = {}
    try:
        query = _ObjProperties(obj_id=plane_id, obj_type=_OBJECT_PLANE)
        fcntl.ioctl(fd, _OBJ_GETPROPERTIES, query)
        ids, values = (_u32 * query.count_props)(), (_u64 * query.count_props)()
        query.props_ptr, query.prop_values_ptr = _array_pointer(ids), _array_pointer(values)
        fcntl.ioctl(fd, _OBJ_GETPROPERTIES, query)
        for prop_id, value in zip(ids, values):
            prop = _Property(prop_id=prop_id)
            fcntl.ioctl(fd, _GETPROPERTY, prop)
            properties[prop.name] = int(value)
    except OSError:
        pass
    return properties


def _read_plane(fd: int, plane_id: int) -> dict:
    plane = _GetPlane(plane_id=plane_id)
    fcntl.ioctl(fd, _GETPLANE, plane)
    formats = (_u32 * plane.count_format_types)()
    plane.format_type_ptr = _array_pointer(formats)
    fcntl.ioctl(fd, _GETPLANE, plane)
    properties = _plane_properties(fd, plane_id)
    return {"id": plane_id, "crtc": plane.crtc_id, "fb": plane.fb_id,
            "possible": plane.possible_crtcs, "formats": set(formats),
            "zpos": properties.get(b"zpos", 0),
            "overlay": properties.get(b"type", _TYPE_OVERLAY) == _TYPE_OVERLAY}


def choose_plane(planes: Iterable[dict], crtc_id: int, crtc_index: int) -> int:
    """Pick the idle overlay plane that sits above everything in use."""
    planes = list(planes)

    def rank(plane: dict) -> tuple[int, int]:
        return plane["zpos"], plane["id"]

    idle = [p for p in planes
            if p["overlay"] and not p["fb"] and not p["crtc"]
            and p["possible"] & (1 << crtc_index)
            and _FORMAT_RGB565 in p["formats"]]
    if not idle:
        raise OverlayError("no spare hardware overlay plane")
    best = max(idle, key=rank)
    if any(p["crtc"] == crtc_id and p["fb"] and rank(p) > rank(best) for p in planes):
        raise OverlayError("no overlay plane above the picture on screen")
    return best["id"]


class _DrmOverlay:
    """One picture on one overlay plane of an open card descriptor."""

    method = "hardware overlay"

    def __init__(self, fd: int, image: Image.Image):
        self.fd = fd
        self._handle = self._fb = self._plane = 0
        try:
            crtc_id, index, mode = self._active_crtc()
            ids = _read_ids(fd, _GETPLANERESOURCES, _PlaneRes(),
                            "plane_id_ptr", "count_planes")
            self._plane = choose_plane((_read_plane(fd, i) for i in ids), crtc_id, index)
            self._make_buffer(image)
            fcntl.ioctl(fd, _SETPLANE, _SetPlane(
                plane_id=self._plane, crtc_id=crtc_id, fb_id=self._fb,
                crtc_w=mode.hdisplay, crtc_h=mode.vdisplay,
                src_w=image.width << 16, src_h=image.height << 16))
        except BaseException:
            self.close()
            raise

    def _active_crtc(self):
        ids = _read_ids(self.fd, _GETRESOURCES, _CardRes(), "crtc_id_ptr", "count_crtcs")
        for index, crtc_id in enumerate(ids):
            crtc = _Crtc(crtc_id=crtc_id)
            fcntl.ioctl(self.fd, _GETCRTC, crtc)
            if crtc.mode_valid and crtc.mode.hdisplay:
                return crtc_id, index, crtc.mode
        raise OverlayError("no active display on this card")

    def _make_buffer(self, image: Image.Image) -> None:
        dumb = _CreateDumb(width=image.width, height=image.height, bpp=16)
        fcntl.ioctl(self.fd, _CREATE_DUMB, dumb)
        self._handle = dumb.handle
        mapping = _MapDumb(handle=dumb.handle)
        fcntl.ioctl(self.fd, _MAP_DUMB, mapping)
        frame = memoryview(pitv_framebuffer.pack_rgb565(image))
        row = image.width * 2
        with mmap.mmap(self.fd, dumb.size, flags=mmap.MAP_SHARED,
                       prot=mmap.PROT_READ | mmap.PROT_WRITE,
                       offset=mapping.offset) as pixels:
            for y in range(image.height):
                pixels[y * dumb.pitch:y * dumb.pitch + row] = frame[y * row:(y + 1) * row]
        command = _FbCmd2(width=image.width, height=image.height,
                          pixel_format=_FORMAT_RGB565)
        command.handles[0], command.pitches[0] = dumb.handle, dumb.pitch
        fcntl.ioctl(self.fd, _ADDFB2, command)
        self._fb = command.fb_id

    def drop_master(self) -> None:
        """Let another program take the display while the picture stays up."""
        fcntl.ioctl(self.fd, _DROP_MASTER)

    def close(self) -> None:
        # Undone explicitly because a borrowed descriptor shares the game's
        # open file: closing our copy would not free anything. Removing the
        # framebuffer also switches off a plane that still shows it.
        if self.fd < 0:
            return
        steps = []
        if self._plane and self._fb:
            steps.append((_SETPLANE, _SetPlane(plane_id=self._plane)))
        if self._fb:
            steps.append((_RMFB, _u32(self._fb)))
        if self._handle:
            steps.append((_DESTROY_DUMB, _DestroyDumb(handle=self._handle)))
        for request, argument in steps:
            try:
                fcntl.ioctl(self.fd, request, argument)
            except OSError:
                pass
        os.close(self.fd)
        self.fd = -1


class _FramebufferOverlay:
    """Fallback: write to /dev/fb0 and put the old pixels back afterwards.

    The display lock is held throughout, so PiTV's own renderer cannot draw
    over the picture."""

    method = "framebuffer"

    def __init__(self, image: Image.Image):
        self._saved = None
        if not pitv_framebuffer.DISPLAY_LOCK.acquire(timeout=5):
            raise OverlayError("the screen is busy")
        try:
            self._saved = pitv_framebuffer.save_screen()
            pitv_framebuffer.display_prepared_frame(pitv_framebuffer.prepare_image(image))
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self._saved is not None:
                pitv_framebuffer.restore_screen(self._saved)
        finally:
            self._saved = None
            pitv_framebuffer.DISPLAY_LOCK.release()


# ── finding the display ──────────────────────────────────────────────
def _card_descriptors(pid: int) -> list[int]:
    folder = f"/proc/{pid}/fd"
    found = []
    try:
        for name in os.listdir(folder):
            try:
                if os.readlink(f"{folder}/{name}").startswith(f"{DRI_DIR}/card"):
                    found.append(int(name))
            except OSError:
                continue
    except OSError:
        pass
    return sorted(found)


def borrow_descriptor(pid: int, descriptor: int) -> int:
    """Duplicate a descriptor out of one of our child processes."""
    libc = ctypes.CDLL(None, use_errno=True)
    pidfd = os.pidfd_open(pid)
    try:
        copy = libc.syscall(_SYS_PIDFD_GETFD, pidfd, descriptor, 0)
        if copy < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return copy
    finally:
        os.close(pidfd)


def show(image: Image.Image, pids: Iterable[int] = (), *, share: bool = False,
         log: Callable[[str], None] = lambda message: None):
    """Show the picture over everything and return an object with close().

    pids:  the program in the foreground, if any, and its children.
    share: let that program take the display while the picture is up. Used for
           Screen Mirror, where a phone may start sending video at any moment.
    """
    problems = []
    borrowed = False
    for pid in pids:
        for descriptor in _card_descriptors(pid):
            borrowed = True
            try:
                return _DrmOverlay(borrow_descriptor(pid, descriptor), image)
            except (OSError, OverlayError) as exc:
                problems.append(f"process {pid}: {exc}")
    if borrowed:
        # That program owns the picture, so /dev/fb0 would not be visible.
        raise OverlayError("; ".join(problems))

    try:
        cards = sorted(name for name in os.listdir(DRI_DIR) if name.startswith("card"))
    except OSError:
        cards = []
    for name in cards:
        try:
            overlay = _DrmOverlay(os.open(f"{DRI_DIR}/{name}", os.O_RDWR | os.O_CLOEXEC), image)
        except (OSError, OverlayError) as exc:
            problems.append(f"{name}: {exc}")
            continue
        if share:
            try:
                overlay.drop_master()
            except OSError as exc:
                log(f"Overlay: could not share the display: {exc}")
        return overlay

    if problems:
        log("Overlay: using /dev/fb0 instead: " + "; ".join(problems))
    try:
        return _FramebufferOverlay(image)
    except OSError as exc:
        raise OverlayError(f"/dev/fb0: {exc}") from exc
