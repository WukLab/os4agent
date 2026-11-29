#!/usr/bin/env python3
"""kwin-screenshot OUT.png [--window]

Screenshot of the KWin workspace (or the active window) via
org.kde.KWin.ScreenShot2.

- Needs a GPU: KWin 6.6 renders screenshots through EGL, so without one
  (QPainter compositing) every request is cancelled, and Spectacle hangs the
  same way. Without a GPU, use desktop-screenshot.
- KWin lets it call ScreenShot2 because the image sets
  KWIN_SCREENSHOT_NO_PERMISSION_CHECKS=1 (KWIN_WAYLAND_NO_PERMISSION_CHECKS
  doesn't cover this interface).
- Run it inside the Plasma session (same DBUS_SESSION_BUS_ADDRESS).
- Writes PNG with the standard library only.
"""
import gc
import os
import struct
import sys
import threading
import zlib

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

out = sys.argv[1]
method = "CaptureActiveWindow" if "--window" in sys.argv[2:] else "CaptureWorkspace"

r, w = os.pipe()
data = bytearray()


def reader():
    while True:
        chunk = os.read(r, 1 << 20)
        if not chunk:
            break
        data.extend(chunk)


t = threading.Thread(target=reader)
t.start()

bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
fds = Gio.UnixFDList.new()
idx = fds.append(w)
os.close(w)
opts = {"include-cursor": GLib.Variant("b", False), "native-resolution": GLib.Variant("b", True)}
reply, _ = bus.call_with_unix_fd_list_sync(
    "org.kde.KWin", "/org/kde/KWin/ScreenShot2", "org.kde.KWin.ScreenShot2", method,
    GLib.Variant("(a{sv}h)", (opts, idx)), GLib.VariantType("(a{sv})"),
    Gio.DBusCallFlags.NONE, 15000, fds, None)
del fds  # drop our duplicate of the write end so the reader sees EOF
gc.collect()
t.join(15)
meta = reply.unpack()[0]

width, height, stride, fmt = meta["width"], meta["height"], meta["stride"], meta["format"]
# QImage::Format: 4 RGB32, 5 ARGB32, 6 ARGB32_Premultiplied -> bytes B,G,R,A (little endian)
#                16 RGBX8888, 17 RGBA8888, 18 RGBA8888_Premultiplied -> bytes R,G,B,A
if fmt in (4, 5, 6):
    order = (2, 1, 0)
elif fmt in (16, 17, 18):
    order = (0, 1, 2)
else:
    sys.exit(f"unsupported QImage format {fmt}")
if len(data) < stride * height:
    sys.exit(f"short read: {len(data)} < {stride * height}")

raw = bytearray()
for y in range(height):
    row = data[y * stride: y * stride + width * 4]
    raw.append(0)  # PNG filter: none
    rgb = bytearray(width * 3)
    rgb[0::3] = row[order[0]::4]
    rgb[1::3] = row[order[1]::4]
    rgb[2::3] = row[order[2]::4]
    raw.extend(rgb)


def chunk(tag, body):
    c = struct.pack(">I", len(body)) + tag + body
    return c + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)


png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) \
    + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")
with open(out, "wb") as f:
    f.write(png)
print(f"{out}: {width}x{height} via {method}")
