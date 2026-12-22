#!/usr/bin/env python3
"""Render PNGs directly to a Linux fbdev device without a separate viewer."""
from __future__ import annotations

import fcntl
import mmap
import os
import struct
import sys
import threading
from typing import Any
from functools import lru_cache

# Serialise framebuffer operations: the carousel worker can update a region
# while the main UI changes screens. RLock permits nested public helpers.
DISPLAY_LOCK = threading.RLock()

from PIL import Image, ImageMath


# Native RGB565 converter: the PiTV Pi framebuffer reports RGB565 (16-bit).
# The compiled helper lives beside this module in /opt/pitv. If it is absent
# or fails to load, the established NumPy/Pillow converters remain available.
_RGB565_PACKER = None
_RGB565_SCALE_PACKER = None
try:
    import ctypes
    _rgb565_library = ctypes.CDLL(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "pitv_rgb565.so")
    )
    _RGB565_PACKER = _rgb565_library.pitv_pack_rgb565
    _RGB565_PACKER.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int,
    ]
    _RGB565_PACKER.restype = None
    try:
        _RGB565_SCALE_PACKER = _rgb565_library.pitv_scale_pack_rgb565_mapped
        _RGB565_SCALE_PACKER.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int,
        ]
        _RGB565_SCALE_PACKER.restype = ctypes.c_int
    except AttributeError:
        # A previous compiled helper may not yet expose the combined scaler.
        _RGB565_SCALE_PACKER = None
except (ImportError, OSError, AttributeError):
    _RGB565_PACKER = None
    _RGB565_SCALE_PACKER = None

NATIVE_RGB565_SCALE_PACK_AVAILABLE = _RGB565_SCALE_PACKER is not None


def _pack_rgb565_native(
    canvas: Image.Image, info: dict[str, Any],
    source_width: int, source_height: int,
):
    """Pack an entire RGB565 framebuffer in native code, if the format matches."""
    if _RGB565_PACKER is None:
        return None
    if (
        info.get("bits_per_pixel") != 16
        or info.get("red") != (11, 5, 0)
        or info.get("green") != (5, 6, 0)
        or info.get("blue") != (0, 5, 0)
        or info.get("transparency", (0, 0, 0))[1] != 0
    ):
        return None

    width, height = int(info["width"]), int(info["height"])
    line_length = int(info["line_length"])
    xoffset_bytes = int(info["xoffset"]) * 2
    rgb = canvas.tobytes()
    frame = bytearray(line_length * height)
    output_view = (ctypes.c_uint8 * len(frame)).from_buffer(frame)
    _RGB565_PACKER(
        ctypes.c_char_p(rgb), output_view,
        width, height, line_length, xoffset_bytes,
        int(sys.byteorder == "big"),
    )
    return {
        # display_prepared_frame accepts mutable buffers, so avoid copying the
        # completed 1.8 MB RGB565 buffer into a second immutable bytes object.
        "frame": frame,
        "info": info,
        "source_width": source_width,
        "source_height": source_height,
        "packing_method": "c-rgb565",
    }


@lru_cache(maxsize=32)
def _native_nearest_index_map(source_length: int, target_length: int):
    """Cache Pillow's exact NEAREST source indices for one resized axis."""
    source_length = max(1, int(source_length))
    target_length = max(1, int(target_length))
    if source_length == target_length:
        return (ctypes.c_uint32 * target_length)(*range(target_length))

    index_image = Image.new("I", (source_length, 1))
    index_image.putdata(list(range(source_length)))
    resized = index_image.resize((target_length, 1), Image.Resampling.NEAREST)
    indices = [int(value) for value in resized.getdata()]
    return (ctypes.c_uint32 * target_length)(*indices)


def _pack_rgb565_scaled_native(
    image: Image.Image, info: dict[str, Any],
    source_width: int, source_height: int, target_size: tuple[int, int],
):
    """Fuse nearest-neighbour scaling and RGB565 packing into one C pass."""
    if _RGB565_SCALE_PACKER is None:
        return None
    if (
        image.size == (int(info["width"]), int(info["height"]))
        or info.get("bits_per_pixel") != 16
        or info.get("red") != (11, 5, 0)
        or info.get("green") != (5, 6, 0)
        or info.get("blue") != (0, 5, 0)
        or info.get("transparency", (0, 0, 0))[1] != 0
    ):
        return None

    width, height = int(info["width"]), int(info["height"])
    content_width, content_height = target_size
    offset_x = (width - content_width) // 2
    offset_y = (height - content_height) // 2
    line_length = int(info["line_length"])
    xoffset_bytes = int(info["xoffset"]) * 2

    # Pillow generates these small maps once per source/target dimension pair.
    # Reusing them keeps the packed output pixel-identical to the old resize.
    xmap = _native_nearest_index_map(source_width, content_width)
    ymap = _native_nearest_index_map(source_height, content_height)
    rgb = image.tobytes()
    frame = bytearray(line_length * height)
    output_view = (ctypes.c_uint8 * len(frame)).from_buffer(frame)
    ok = _RGB565_SCALE_PACKER(
        ctypes.c_char_p(rgb), output_view, xmap, ymap,
        source_width, source_height, width, height,
        content_width, content_height, offset_x, offset_y,
        line_length, xoffset_bytes,
        int(sys.byteorder == "big"),
    )
    if not ok:
        return None
    return {
        "frame": frame,
        "info": info,
        "source_width": source_width,
        "source_height": source_height,
        "packing_method": "c-rgb565-scale-pack",
    }


FBIOGET_VSCREENINFO = 0x4600
FBIOGET_FSCREENINFO = 0x4602
FBIOPAN_DISPLAY = 0x4606
_VAR_INFO_SIZE = 160
_FIX_INFO_FORMAT = "@16sLIIIIHHHILIIHHH2x"
_FIX_INFO_SIZE = struct.calcsize(_FIX_INFO_FORMAT)


def _component(value: int, offset: int, length: int, msb_right: int, label: str) -> int:
    if length <= 0:
        return 0
    if msb_right:
        raise RuntimeError(f"Unsupported framebuffer {label} bitfield (msb_right={msb_right}).")
    return ((value * ((1 << length) - 1) + 127) // 255) << offset


def _pack_with_numpy(canvas: Image.Image, info: dict[str, Any]):
    """Fast optional vectorised pixel packing; safely fall back if NumPy cannot help."""
    bits = int(info["bits_per_pixel"])
    if bits not in (16, 24, 32):
        return None
    try:
        import numpy as np
    except ImportError:
        return None

    try:
        pixels = np.asarray(canvas, dtype=np.uint8)
        height, width = pixels.shape[:2]
        packed = np.zeros((height, width), dtype=np.uint32)
        for channel_index, field in enumerate((info["red"], info["green"], info["blue"])):
            offset, length, msb_right = field
            if msb_right:
                return None
            if length <= 0:
                continue
            maximum = (1 << length) - 1
            component = (
                (pixels[:, :, channel_index].astype(np.uint32) * maximum + 127) // 255
            )
            packed |= component << int(offset)

        trans_offset, trans_length, trans_msb_right = info["transparency"]
        if trans_msb_right:
            return None
        if trans_length > 0:
            packed |= np.uint32(((1 << trans_length) - 1) << trans_offset)

        if bits == 16:
            raw = np.ascontiguousarray(packed.astype(np.uint16)).tobytes()
        elif bits == 32:
            raw = np.ascontiguousarray(packed.astype(np.uint32)).tobytes()
        else:
            byte_view = np.ascontiguousarray(packed).view(np.uint8).reshape(height, width, 4)
            byte_view = byte_view[:, :, :3] if sys.byteorder == "little" else byte_view[:, :, 1:4]
            raw = np.ascontiguousarray(byte_view).tobytes()

        bytes_per_pixel = int(info["bytes_per_pixel"])
        row_bytes = width * bytes_per_pixel
        if len(raw) != row_bytes * height:
            return None
        line_length = int(info["line_length"])
        pixel_start = int(info["xoffset"]) * bytes_per_pixel
        frame = bytearray(line_length * height)
        if pixel_start == 0 and line_length == row_bytes:
            frame[:] = raw
        else:
            for y in range(height):
                src = y * row_bytes
                dst = y * line_length + pixel_start
                frame[dst:dst + row_bytes] = raw[src:src + row_bytes]
        return {
            "frame": bytes(frame),
            "info": info,
            "source_width": int(canvas.width),
            "source_height": int(canvas.height),
            "packing_method": "numpy-vectorized",
        }
    except Exception:
        # Optional acceleration must never prevent the known-good renderer
        # from drawing. Any unsupported NumPy/Pillow combination uses fallback.
        return None


def _pack_with_pillow_math(canvas: Image.Image, info: dict[str, Any]):
    """Pack uncommon 16/32-bit framebuffer layouts in Pillow's native pixel engine."""
    bits = int(info["bits_per_pixel"])
    if bits not in (16, 32):
        return None

    try:
        red_image, green_image, blue_image = (
            channel.convert("I") for channel in canvas.split()
        )
        red, green, blue = info["red"], info["green"], info["blue"]
        transparency = info["transparency"]
        alpha = ((1 << transparency[1]) - 1) << transparency[0] if transparency[1] else 0

        if hasattr(ImageMath, "lambda_eval"):
            def component(source, field):
                offset, length, _msb_right = field
                if length <= 0:
                    return 0
                maximum = (1 << length) - 1
                return (((source * maximum + 127) / 255) << offset)

            def expression(values):
                value = component(values["R"], red)
                value = value | component(values["G"], green)
                value = value | component(values["B"], blue)
                if alpha:
                    value = value | alpha
                return value

            packed_image = ImageMath.lambda_eval(
                expression, R=red_image, G=green_image, B=blue_image
            )
        else:
            def term(name, field):
                offset, length, _msb_right = field
                if length <= 0:
                    return "0"
                maximum = (1 << length) - 1
                return "(((" + name + " * " + str(maximum) + " + 127) / 255) << " + str(offset) + ")"
            terms = [term("R", red), term("G", green), term("B", blue)]
            if alpha:
                terms.append(str(alpha))
            packed_image = ImageMath.eval(
                " | ".join("(" + item + ")" for item in terms),
                R=red_image, G=green_image, B=blue_image,
            )

        if packed_image.mode != "I":
            packed_image = packed_image.convert("I")
        if bits == 16:
            raw = packed_image.convert(
                "I;16L" if sys.byteorder == "little" else "I;16B"
            ).tobytes()
        else:
            # Pillow's mode-I storage uses native-endian 32-bit integers, which
            # matches the framebuffer's native byte order.
            raw = packed_image.tobytes()

        width, height = int(info["width"]), int(info["height"])
        bytes_per_pixel = int(info["bytes_per_pixel"])
        row_bytes = width * bytes_per_pixel
        if len(raw) != row_bytes * height:
            return None

        line_length = int(info["line_length"])
        pixel_start = int(info["xoffset"]) * bytes_per_pixel
        frame = bytearray(line_length * height)
        if pixel_start == 0 and line_length == row_bytes:
            frame[:] = raw
        else:
            for y in range(height):
                src = y * row_bytes
                dst = y * line_length + pixel_start
                frame[dst:dst + row_bytes] = raw[src:src + row_bytes]
        return bytes(frame)
    except (AttributeError, OverflowError, TypeError, ValueError):
        # Keep the established generic conversion as a compatibility fallback.
        return None



def _framebuffer_info(fd: int) -> dict[str, Any]:
    var_buf = bytearray(_VAR_INFO_SIZE)
    fcntl.ioctl(fd, FBIOGET_VSCREENINFO, var_buf, True)
    var = struct.unpack("=40I", var_buf)

    xres, yres, xvirt, yvirt, xoff, yoff, bpp = var[:7]
    red = (var[8], var[9], var[10])
    green = (var[11], var[12], var[13])
    blue = (var[14], var[15], var[16])
    transp = (var[17], var[18], var[19])

    if xres <= 0 or yres <= 0 or xvirt < xres or yvirt < yres:
        raise RuntimeError(f"Invalid framebuffer geometry: visible={xres}x{yres}, virtual={xvirt}x{yvirt}.")
    if bpp not in (16, 24, 32):
        raise RuntimeError(f"Unsupported framebuffer depth: {bpp} bits per pixel (expected 16, 24 or 32).")
    for label, field in (("red", red), ("green", green), ("blue", blue), ("transparency", transp)):
        offset, length, msb_right = field
        if offset + length > bpp:
            raise RuntimeError(f"Invalid framebuffer {label} bitfield: offset={offset}, length={length}, bpp={bpp}.")
        if msb_right and length:
            raise RuntimeError(f"Unsupported framebuffer {label} bitfield with msb_right={msb_right}.")
    if not all(field[1] for field in (red, green, blue)):
        raise RuntimeError("Framebuffer does not expose usable red, green and blue pixel fields.")

    fix_buf = bytearray(_FIX_INFO_SIZE)
    fcntl.ioctl(fd, FBIOGET_FSCREENINFO, fix_buf, True)
    fix = struct.unpack(_FIX_INFO_FORMAT, fix_buf)
    line_length = fix[9]
    memory_length = fix[2]
    bytes_per_pixel = bpp // 8
    if line_length < xvirt * bytes_per_pixel:
        raise RuntimeError(
            f"Framebuffer stride is too short: stride={line_length}, "
            f"virtual width={xvirt}, pixel bytes={bytes_per_pixel}."
        )
    if memory_length <= 0:
        memory_length = line_length * yvirt
    required = (yoff + yres) * line_length
    if required > memory_length:
        raise RuntimeError(f"Framebuffer mapping is too small: need {required} bytes, device reports {memory_length}.")

    return {
        "width": xres,
        "height": yres,
        "virtual_width": xvirt,
        "virtual_height": yvirt,
        "xoffset": xoff,
        "yoffset": yoff,
        "bits_per_pixel": bpp,
        "bytes_per_pixel": bytes_per_pixel,
        "line_length": line_length,
        "memory_length": memory_length,
        "red": red,
        "green": green,
        "blue": blue,
        "transparency": transp,
    }


def prepare_png(path: str, device: str = "/dev/fb0") -> dict[str, Any]:
    """Load a PNG and prepare it for fbdev display."""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"PNG file does not exist: {path}")
    with Image.open(path) as opened:
        image = opened.convert("RGB")
    return prepare_image(image, device)


def prepare_image(image: Image.Image, device: str = "/dev/fb0") -> dict[str, Any]:
    """Prepare an existing Pillow image directly, avoiding PNG disk I/O."""
    if not os.access(device, os.R_OK | os.W_OK):
        raise PermissionError(f"Framebuffer is not readable and writable: {device}")
    with open(device, "r+b", buffering=0) as fb:
        info = _framebuffer_info(fb.fileno())

    width, height = info["width"], info["height"]
    image = image.convert("RGB")
    source_width, source_height = image.size
    scale = min(width / source_width, height / source_height)
    target_size = (
        max(1, min(width, round(source_width * scale))),
        max(1, min(height, round(source_height * scale))),
    )

    # If the input is smaller than the framebuffer, avoid creating a second
    # full-resolution Pillow image. The C helper scales and packs the source
    # directly into RGB565; older helpers and unusual framebuffer formats use
    # the established conversion path below.
    if image.size != (width, height):
        scaled_native = _pack_rgb565_scaled_native(
            image, info, source_width, source_height, target_size
        )
        if scaled_native is not None:
            return scaled_native

    if image.size == (width, height):
        # The V2 renderer already prepares a full native-size canvas. Reuse it
        # instead of allocating and copying a second full-resolution image.
        canvas = image
    else:
        if image.size != target_size:
            image = image.resize(target_size, Image.Resampling.NEAREST)
        canvas = Image.new("RGB", (width, height), (0, 0, 0))
        canvas.paste(image, ((width - image.width) // 2, (height - image.height) // 2))
    red, green, blue = info["red"], info["green"], info["blue"]
    bytes_per_pixel = info["bytes_per_pixel"]
    line_length = info["line_length"]
    xoffset = info["xoffset"]
    transparency = info["transparency"]

    # Fast paths for the usual little-endian RGB888 / XRGB8888 framebuffer
    # layouts. Pillow performs channel packing in native code; the generic
    # fallback below is intentionally retained for unusual bitfield layouts.
    standard_bgr = (
        sys.byteorder == "little"
        and red == (16, 8, 0)
        and green == (8, 8, 0)
        and blue == (0, 8, 0)
        and xoffset == 0
    )
    packed = None
    if standard_bgr and bytes_per_pixel == 3 and transparency[1] == 0:
        packed = canvas.tobytes("raw", "BGR")
    elif (standard_bgr and bytes_per_pixel == 4
          and transparency == (24, 8, 0)):
        packed = canvas.convert("RGBA").tobytes("raw", "BGRA")
    elif (standard_bgr and bytes_per_pixel == 4
          and transparency[1] == 0):
        packed = canvas.tobytes("raw", "BGRX")

    if packed is not None:
        row_bytes = width * bytes_per_pixel
        frame = bytearray(line_length * height)
        if line_length == row_bytes:
            frame[:] = packed
        else:
            for y in range(height):
                src = y * row_bytes
                dst = y * line_length
                frame[dst:dst + row_bytes] = packed[src:src + row_bytes]
        return {
            "frame": bytes(frame),
            "info": info,
            "source_width": source_width,
            "source_height": source_height,
            "packing_method": "pillow-raw",
        }

    # PiTV's actual framebuffer is RGB565. Prefer this single native call before
    # falling back to generic pixel conversion (which takes seconds on a Pi Zero).
    native_rgb565 = _pack_rgb565_native(canvas, info, source_width, source_height)
    if native_rgb565 is not None:
        return native_rgb565

    vectorised = _pack_with_numpy(canvas, info)
    if vectorised is not None:
        return vectorised

    packed_frame = _pack_with_pillow_math(canvas, info)
    if packed_frame is not None:
        return {
            "frame": packed_frame,
            "info": info,
            "source_width": source_width,
            "source_height": source_height,
            "packing_method": "pillow-imagemath",
        }

    rgb = canvas.tobytes()
    alpha = ((1 << transparency[1]) - 1) << transparency[0] if transparency[1] else 0
    red_lut = tuple(_component(v, *red, "red") for v in range(256))
    green_lut = tuple(_component(v, *green, "green") for v in range(256))
    blue_lut = tuple(_component(v, *blue, "blue") for v in range(256))

    # Store only one visible page. This buffer is built ahead of time when
    # requested by the Imposter setup thread; showing it is a single memory copy.
    frame = bytearray(line_length * height)
    pixel_start = xoffset * bytes_per_pixel
    colour_cache: dict[int, bytes] = {}
    for y in range(height):
        row_start = y * line_length + pixel_start
        rgb_start = y * width * 3
        for x in range(width):
            pos = rgb_start + x * 3
            key = (rgb[pos] << 16) | (rgb[pos + 1] << 8) | rgb[pos + 2]
            packed_bytes = colour_cache.get(key)
            if packed_bytes is None:
                packed = (red_lut[rgb[pos]] | green_lut[rgb[pos + 1]]
                          | blue_lut[rgb[pos + 2]] | alpha)
                packed_bytes = packed.to_bytes(bytes_per_pixel, sys.byteorder)
                colour_cache[key] = packed_bytes
            start = row_start + x * bytes_per_pixel
            frame[start:start + bytes_per_pixel] = packed_bytes

    return {
        "frame": bytes(frame),
        "info": info,
        "source_width": source_width,
        "source_height": source_height,
        "packing_method": "python-per-pixel",
    }


def _pan_to_page(fd: int, target_yoffset: int) -> None:
    """Ask fbdev to switch the visible scanout page, when the driver supports it."""
    var_buf = bytearray(_VAR_INFO_SIZE)
    fcntl.ioctl(fd, FBIOGET_VSCREENINFO, var_buf, True)
    var = list(struct.unpack("=40I", var_buf))
    var[5] = int(target_yoffset)  # yoffset in struct fb_var_screeninfo
    var_buf[:] = struct.pack("=40I", *var)
    fcntl.ioctl(fd, FBIOPAN_DISPLAY, var_buf, True)


def _display_prepared_frame_unlocked(prepared: dict[str, Any], device: str = "/dev/fb0") -> dict[str, Any]:
    """Display a prepared frame, using a page flip if fbdev exposes two pages."""
    if not os.access(device, os.R_OK | os.W_OK):
        raise PermissionError(f"Framebuffer is not readable and writable: {device}")
    captured = prepared.get("info")
    frame = prepared.get("frame")
    if not isinstance(captured, dict) or not isinstance(frame, (bytes, bytearray, memoryview)):
        raise ValueError("Prepared framebuffer image is malformed.")

    with open(device, "r+b", buffering=0) as fb:
        info = _framebuffer_info(fb.fileno())
        geometry_keys = (
            "width", "height", "virtual_width", "virtual_height",
            "bits_per_pixel", "bytes_per_pixel", "line_length", "memory_length",
            "xoffset", "red", "green", "blue", "transparency",
        )
        if any(info.get(key) != captured.get(key) for key in geometry_keys):
            raise RuntimeError("Framebuffer geometry changed after the image was prepared.")
        height, line_length = info["height"], info["line_length"]
        if len(frame) != height * line_length:
            raise RuntimeError("Prepared framebuffer image has an unexpected size.")

        with mmap.mmap(
            fb.fileno(), info["memory_length"],
            flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE,
        ) as mapped:
            current_y = info["yoffset"]
            if (info["virtual_height"] >= 2 * height
                    and info["memory_length"] >= 2 * height * line_length):
                back_y = 0 if current_y >= height else height
                back_start = back_y * line_length
                mapped[back_start:back_start + len(frame)] = frame
                try:
                    _pan_to_page(fb.fileno(), back_y)
                    return {
                        "device": device, "width": info["width"], "height": info["height"],
                        "bits_per_pixel": info["bits_per_pixel"], "stride": line_length,
                        "source_width": prepared.get("source_width"),
                        "source_height": prepared.get("source_height"),
                        "page_flip": True,
                    }
                except OSError:
                    # Some fbdev drivers report virtual space but do not support
                    # panning. Fall back to the fast single-copy update.
                    pass

            visible_start = current_y * line_length
            mapped[visible_start:visible_start + len(frame)] = frame

    return {
        "device": device,
        "width": info["width"],
        "height": info["height"],
        "bits_per_pixel": info["bits_per_pixel"],
        "stride": info["line_length"],
        "source_width": prepared.get("source_width"),
        "source_height": prepared.get("source_height"),
        "page_flip": False,
    }


def display_prepared_frame(prepared: dict[str, Any], device: str = "/dev/fb0") -> dict[str, Any]:
    with DISPLAY_LOCK:
        return _display_prepared_frame_unlocked(prepared, device)


def display_png(path: str, device: str = "/dev/fb0") -> dict[str, Any]:
    """Prepare and display a PNG directly through fbdev, without an external viewer."""
    return display_prepared_frame(prepare_png(path, device), device)


def _display_png_region_unlocked(
    path: str,
    device: str = "/dev/fb0",
    region: tuple[int, int, int, int] = (0, 615, 1280, 654),
) -> dict[str, Any]:
    """Snap-update one rectangle, using page flipping when fbdev supports it.

    Region coordinates refer to the source PNG. A complete back page is prepared
    from the current screen and flipped in one operation where possible. Otherwise
    only the requested band is copied into the visible page.
    """
    if not os.path.isfile(path):
        raise FileNotFoundError(f"PNG file does not exist: {path}")
    if not os.access(device, os.R_OK | os.W_OK):
        raise PermissionError(f"Framebuffer is not readable and writable: {device}")

    with Image.open(path) as opened:
        image = opened.convert("RGB")
    source_width, source_height = image.size
    left, top, right, bottom = (int(value) for value in region)
    if not (0 <= left < right <= source_width and 0 <= top < bottom <= source_height):
        raise ValueError(
            f"Region {region!r} is outside the source image "
            f"{source_width}x{source_height}."
        )

    with open(device, "r+b", buffering=0) as fb:
        info = _framebuffer_info(fb.fileno())
        width, height = info["width"], info["height"]
        scale = min(width / source_width, height / source_height)
        target_width = max(1, min(width, round(source_width * scale)))
        target_height = max(1, min(height, round(source_height * scale)))
        image_left = (width - target_width) // 2
        image_top = (height - target_height) // 2
        x_scale = target_width / source_width
        y_scale = target_height / source_height
        dest_left = image_left + round(left * x_scale)
        dest_top = image_top + round(top * y_scale)
        dest_right = image_left + round(right * x_scale)
        dest_bottom = image_top + round(bottom * y_scale)
        dest_width = dest_right - dest_left
        dest_height = dest_bottom - dest_top
        if dest_width <= 0 or dest_height <= 0:
            raise RuntimeError(f"Framebuffer region has invalid size: {dest_width}x{dest_height}.")

        if image.size != (target_width, target_height):
            image = image.resize((target_width, target_height), resample=Image.Resampling.NEAREST)
        band = image.crop((
            dest_left - image_left, dest_top - image_top,
            dest_right - image_left, dest_bottom - image_top,
        ))
        pixels = band.tobytes()
        red, green, blue = info["red"], info["green"], info["blue"]
        alpha = ((1 << info["transparency"][1]) - 1) << info["transparency"][0] if info["transparency"][1] else 0
        bpp = info["bytes_per_pixel"]
        line_length = info["line_length"]
        pixel_start = (info["xoffset"] + dest_left) * bpp
        red_lut = tuple(_component(v, *red, "red") for v in range(256))
        green_lut = tuple(_component(v, *green, "green") for v in range(256))
        blue_lut = tuple(_component(v, *blue, "blue") for v in range(256))
        colour_cache: dict[int, bytes] = {}
        rows = []
        for y in range(dest_height):
            row = bytearray(dest_width * bpp)
            src_start = y * dest_width * 3
            for x in range(dest_width):
                pos = src_start + x * 3
                key = (pixels[pos] << 16) | (pixels[pos + 1] << 8) | pixels[pos + 2]
                packed_bytes = colour_cache.get(key)
                if packed_bytes is None:
                    packed = (red_lut[pixels[pos]] | green_lut[pixels[pos + 1]]
                              | blue_lut[pixels[pos + 2]] | alpha)
                    packed_bytes = packed.to_bytes(bpp, sys.byteorder)
                    colour_cache[key] = packed_bytes
                row_start = x * bpp
                row[row_start:row_start + bpp] = packed_bytes
            rows.append(bytes(row))

        with mmap.mmap(
            fb.fileno(), info["memory_length"],
            flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE,
        ) as mapped:
            current_y = info["yoffset"]
            if (info["virtual_height"] >= 2 * height
                    and info["memory_length"] >= 2 * height * line_length):
                page_start = current_y * line_length
                staged = bytearray(mapped[page_start:page_start + height * line_length])
                for y, row in enumerate(rows):
                    row_start = (dest_top + y) * line_length + pixel_start
                    staged[row_start:row_start + len(row)] = row
                back_y = 0 if current_y >= height else height
                back_start = back_y * line_length
                mapped[back_start:back_start + len(staged)] = staged
                try:
                    _pan_to_page(fb.fileno(), back_y)
                    return {
                        "device": device, "region": region, "width": dest_width,
                        "height": dest_height, "left": dest_left, "top": dest_top,
                        "bits_per_pixel": info["bits_per_pixel"], "page_flip": True,
                    }
                except OSError:
                    pass

            first_offset = (current_y + dest_top) * line_length
            last_offset = first_offset + dest_height * line_length
            staged_band = bytearray(mapped[first_offset:last_offset])
            for y, row in enumerate(rows):
                row_start = y * line_length + pixel_start
                staged_band[row_start:row_start + len(row)] = row
            mapped[first_offset:last_offset] = staged_band

    return {
        "device": device, "region": region, "width": dest_width,
        "height": dest_height, "left": dest_left, "top": dest_top,
        "bits_per_pixel": info["bits_per_pixel"], "page_flip": False,
    }



def display_png_region(
    path: str,
    device: str = "/dev/fb0",
    region: tuple[int, int, int, int] = (0, 615, 1280, 654),
) -> dict[str, Any]:
    """Thread-safe regional update for an existing PNG."""
    with DISPLAY_LOCK:
        return _display_png_region_unlocked(path, device, region)


def display_image_region(
    image: Image.Image,
    region: tuple[int, int, int, int],
    device: str = "/dev/fb0",
    source_size: tuple[int, int] = (1280, 720),
) -> dict[str, Any]:
    """Write an image into one framebuffer rectangle without a full-frame render.

    The image contains only the destination rectangle; region positions it in
    the renderer's logical source space. Only the visible page is updated.
    """
    with DISPLAY_LOCK:
        return _display_image_region_unlocked(image, region, device, source_size)


def _display_image_region_unlocked(
    image: Image.Image,
    region: tuple[int, int, int, int],
    device: str,
    source_size: tuple[int, int],
) -> dict[str, Any]:
    if not os.access(device, os.R_OK | os.W_OK):
        raise PermissionError(f"Framebuffer is not readable and writable: {device}")
    logical_width, logical_height = (int(source_size[0]), int(source_size[1]))
    left, top, right, bottom = (int(value) for value in region)
    if not (logical_width > 0 and logical_height > 0
            and 0 <= left < right <= logical_width
            and 0 <= top < bottom <= logical_height):
        raise ValueError(f"Invalid regional framebuffer bounds: {region!r}.")

    image = image.convert("RGB")
    if image.size != (right - left, bottom - top):
        image = image.resize((right - left, bottom - top), Image.Resampling.NEAREST)

    with open(device, "r+b", buffering=0) as fb:
        info = _framebuffer_info(fb.fileno())
        width, height = int(info["width"]), int(info["height"])
        scale = min(width / logical_width, height / logical_height)
        target_width = max(1, min(width, round(logical_width * scale)))
        target_height = max(1, min(height, round(logical_height * scale)))
        image_left = (width - target_width) // 2
        image_top = (height - target_height) // 2
        dest_left = image_left + round(left * scale)
        dest_top = image_top + round(top * scale)
        dest_right = image_left + round(right * scale)
        dest_bottom = image_top + round(bottom * scale)
        dest_width = dest_right - dest_left
        dest_height = dest_bottom - dest_top
        if dest_width <= 0 or dest_height <= 0:
            raise RuntimeError("Regional framebuffer target has zero area.")

        if image.size != (dest_width, dest_height):
            image = image.resize((dest_width, dest_height), Image.Resampling.NEAREST)

        # Pack the strip with PiTV's native converter, using the strip's stride.
        region_info = dict(info)
        region_info.update({
            "width": dest_width,
            "height": dest_height,
            "virtual_width": dest_width,
            "virtual_height": dest_height,
            "xoffset": 0,
            "yoffset": 0,
            "line_length": dest_width * int(info["bytes_per_pixel"]),
            "memory_length": dest_width * dest_height * int(info["bytes_per_pixel"]),
        })
        packed = _pack_rgb565_native(image, region_info, dest_width, dest_height)
        if packed is None:
            packed = _pack_with_numpy(image, region_info)
        if packed is None:
            pillow_packed = _pack_with_pillow_math(image, region_info)
            if pillow_packed is not None:
                packed = {"frame": pillow_packed, "packing_method": "pillow-imagemath"}
        if packed is None:
            raise RuntimeError(
                "Fast regional packing is unavailable for this framebuffer format; "
                "the carousel animation was stopped safely."
            )

        frame = packed["frame"]
        bytes_per_pixel = int(info["bytes_per_pixel"])
        row_bytes = dest_width * bytes_per_pixel
        if len(frame) != row_bytes * dest_height:
            raise RuntimeError("Regional framebuffer packer returned an unexpected buffer size.")
        base_x = (int(info["xoffset"]) + dest_left) * bytes_per_pixel
        base_y = int(info["yoffset"]) + dest_top
        with mmap.mmap(
            fb.fileno(), info["memory_length"],
            flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE,
        ) as mapped:
            for row in range(dest_height):
                src_start = row * row_bytes
                dst_start = (base_y + row) * int(info["line_length"]) + base_x
                mapped[dst_start:dst_start + row_bytes] = frame[src_start:src_start + row_bytes]

    return {
        "device": device,
        "region": (dest_left, dest_top, dest_right, dest_bottom),
        "width": dest_width,
        "height": dest_height,
        "bits_per_pixel": info["bits_per_pixel"],
        "packing_method": packed.get("packing_method", "native"),
        "partial_write": True,
    }


def pack_rgb565(image: Image.Image) -> bytes | bytearray:
    """Pack an image as tightly packed RGB565, using the fastest converter available."""
    image = image.convert("RGB")
    width, height = image.size
    info = {
        "width": width, "height": height,
        "virtual_width": width, "virtual_height": height,
        "xoffset": 0, "yoffset": 0,
        "bits_per_pixel": 16, "bytes_per_pixel": 2,
        "line_length": width * 2, "memory_length": width * height * 2,
        "red": (11, 5, 0), "green": (5, 6, 0), "blue": (0, 5, 0),
        "transparency": (0, 0, 0),
    }
    packed = _pack_rgb565_native(image, info, width, height) or _pack_with_numpy(image, info)
    frame = packed["frame"] if packed else _pack_with_pillow_math(image, info)
    if frame is None:
        raise RuntimeError("No RGB565 converter is available.")
    return frame


def save_screen(device: str = "/dev/fb0") -> dict[str, Any]:
    """Copy the visible page so restore_screen() can put it back."""
    with DISPLAY_LOCK, open(device, "r+b", buffering=0) as fb:
        info = _framebuffer_info(fb.fileno())
        size = info["height"] * info["line_length"]
        start = info["yoffset"] * info["line_length"]
        with mmap.mmap(fb.fileno(), info["memory_length"],
                       flags=mmap.MAP_SHARED, prot=mmap.PROT_READ) as mapped:
            return {"yoffset": info["yoffset"], "pixels": mapped[start:start + size]}


def restore_screen(saved: dict[str, Any], device: str = "/dev/fb0") -> None:
    """Put back a page from save_screen(), on the page it was taken from."""
    pixels = saved["pixels"]
    with DISPLAY_LOCK, open(device, "r+b", buffering=0) as fb:
        info = _framebuffer_info(fb.fileno())
        if len(pixels) != info["height"] * info["line_length"]:
            return                       # the display mode changed meanwhile
        with mmap.mmap(fb.fileno(), info["memory_length"],
                       flags=mmap.MAP_SHARED,
                       prot=mmap.PROT_READ | mmap.PROT_WRITE) as mapped:
            start = saved["yoffset"] * info["line_length"]
            mapped[start:start + len(pixels)] = pixels
        if info["yoffset"] != saved["yoffset"]:
            _pan_to_page(fb.fileno(), saved["yoffset"])


def _clear_framebuffer_unlocked(device: str = "/dev/fb0") -> None:
    """Clear the visible framebuffer to opaque black."""
    if not os.access(device, os.R_OK | os.W_OK):
        raise PermissionError(f"Framebuffer is not readable and writable: {device}")

    with open(device, "r+b", buffering=0) as fb:
        info = _framebuffer_info(fb.fileno())
        width, height = info["width"], info["height"]
        bytes_per_pixel = info["bytes_per_pixel"]
        line_length = info["line_length"]
        xoffset, yoffset = info["xoffset"], info["yoffset"]
        transp = info["transparency"]
        alpha = ((1 << transp[1]) - 1) << transp[0] if transp[1] else 0
        black_pixel = alpha.to_bytes(bytes_per_pixel, sys.byteorder)
        black_row = black_pixel * width

        frame = bytearray(info["memory_length"])
        for y in range(height):
            offset = (yoffset + y) * line_length + xoffset * bytes_per_pixel
            frame[offset:offset + len(black_row)] = black_row

        with mmap.mmap(
            fb.fileno(), info["memory_length"],
            flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE,
        ) as mapped:
            mapped[:] = frame


def clear_framebuffer(device: str = "/dev/fb0") -> None:
    with DISPLAY_LOCK:
        _clear_framebuffer_unlocked(device)


def blank_for_external_video(device: str = "/dev/fb0") -> dict[str, Any]:
    """Blank every page and make page 0 the visible scanout page.

    PiTV's renderer page-flips between two framebuffer pages. External video
    writers such as GStreamer's fbdevsink always write at y=0, so if PiTV had
    last flipped to the second page their output would land in the hidden page
    and the TV would show black. Returns the visible geometry for callers that
    need to size a video pipeline.
    """
    with DISPLAY_LOCK:
        _clear_framebuffer_unlocked(device)
        with open(device, "r+b", buffering=0) as fb:
            info = _framebuffer_info(fb.fileno())
            if info["yoffset"] or info["xoffset"]:
                try:
                    _pan_to_page(fb.fileno(), 0)
                except OSError:
                    pass
                info = _framebuffer_info(fb.fileno())
        return {
            "width": info["width"],
            "height": info["height"],
            "bits_per_pixel": info["bits_per_pixel"],
            "yoffset": info["yoffset"],
        }
