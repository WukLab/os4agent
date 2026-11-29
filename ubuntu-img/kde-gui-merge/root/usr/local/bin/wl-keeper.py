#!/usr/bin/env python3
"""wl-keeper: keep a Wayland app's connection alive and move its windows between compositors.

  wl-keeper [-c CONTROL] [-p PROTOCOL_DIR]... [-v] LISTEN UPSTREAM0 [UPSTREAM1 ...]

The app connects to LISTEN (its WAYLAND_DISPLAY) and never sees that
connection break. Toward the app, the keeper is the compositor. Toward the
current UPSTREAM compositor, it is an ordinary client that forwards the
app's requests and the compositor's events, translating object ids both
ways.

Hand-off (control `to N`), and re-attach after the upstream dies:
  1. Tell the app what can't follow it:
     - keyboard/pointer leave, and data-device leave for a drag over it;
     - popup_done;
     - done for pending frame callbacks, discarded for presentation feedback,
       a dead token for a pending activation token;
     - release for busy buffers that won't be shown again;
     - cancelled for clipboard and drag sources it no longer owns;
     - removed for tablets, tools and pads;
     - the incoming selection cleared.
  2. Drop the old upstream. Connect the new one; map the globals the app
     bound, by interface and order. A global the new one lacks (an output)
     is removed from the app; one it has extra is announced.
  3. Replay every live object in creation order, then the state they set
     (title, app_id, scale, regions...) in the order it was last set. shm
     pools are re-created from the fds the keeper kept, so no pixels are
     copied.
  4. Commit each toplevel. On the new compositor's first configure, the
     keeper acks it and re-attaches the last buffer (instant picture). The
     app also gets the configure and repaints at the new size if it
     changed.
  5. If the app owned the clipboard (or primary selection), its source was
     replayed too; the keeper sets it as the selection again at the app's
     first keyboard enter (KWin only takes a selection from the focused
     client, with an input serial).

Any toolkit works (GTK, Qt, Chromium...), because only the keeper
reconnects. Messages are decoded with the protocol XMLs (-p); globals
without an XML, and GPU buffer globals (dmabuf, wl_drm), are hidden from
the app.

SIGTERM is passed on to the connected apps before the keeper exits: KWin
attributes the app's windows to the keeper, so its "terminate" for a hung
window arrives here.

Control (one command per connection): to N | next | status | census | hold [LABEL] | release
  hold: the app gets no input (keyboard, pointer, touch, gestures, text input, tablets) until
  release: it is told it lost focus, and the compositor's input events are dropped while the
  keeper keeps following the focus. Nor is it asked to close a window (the title bar's close
  button, alt+F4, the task bar's Close: xdg_toplevel.close, dropped and logged). release gives the focus back where the compositor has it.
  Used around a fork merge, so the app can't change between the check and the merge.
  hold LABEL: the same, under an overlay: over each of the app's windows (each toplevel, at its
  window geometry), the keeper's own subsurface, a translucent tint with LABEL, which the app
  never sees and the pointer passes through. It follows a window's size, covers windows the app
  maps meanwhile, comes back after a move to another compositor, and goes with release (a plain
  hold leaves it, as a merge's does). For an app lent to an agent: the human sees it's busy, and
  can't change it.
  status's first line counts the input delivered to the apps (keys, buttons, scrolls, touches,
  text input): a fork merge reads it to tell whether anyone used the app since the fork.
  census: JSON per app connection: the globals it bound, and every request
  (with how it is replayed) and event it used, with counts.
"""
import argparse
import glob
import json
import os
import selectors
import signal
import socket
import struct
import sys
import time
import traceback
import xml.etree.ElementTree as ET

SERVER_ID_START = 0xFF000000
MAX_FDS_PER_SEND = 28          # libwayland reads at most 28 fds per recvmsg
REATTACH_EVERY = 1.0           # seconds between re-attach attempts after the upstream died
DEFAULT_PROTOCOLS = ["/usr/share/wayland/wayland.xml", "/usr/share/wayland",
                     "/usr/share/wayland-protocols", "/usr/share/plasma-wayland-protocols",
                     "/usr/share/gm-wayland-protocols"]

# Objects that can't be re-created on another compositor; they are dropped (with the events
# the app needs to let go of them) at hand-off.
NONREPLAY = {
    "wl_callback", "xdg_popup", "xdg_activation_token_v1", "zxdg_imported_v2", "zxdg_imported_v1",
    "wl_data_offer", "zwp_primary_selection_offer_v1", "wp_presentation_feedback",
}
# Input held (control "hold"): every event of these interfaces is dropped, except the ones listed
HELD_INPUT = {
    "wl_keyboard": {"keymap", "repeat_info"}, "wl_pointer": set(), "wl_touch": set(),
    "zwp_relative_pointer_v1": set(), "zwp_pointer_gesture_swipe_v1": set(),
    "zwp_pointer_gesture_pinch_v1": set(), "zwp_pointer_gesture_hold_v1": set(),
    "zwp_text_input_v3": set(), "zwp_text_input_v1": set(), "zwp_text_input_v2": set(),
    "zwp_tablet_tool_v2": {"type", "hardware_serial", "hardware_id_wacom", "capability", "done", "removed"},
    "zwp_tablet_pad_v2": {"group", "path", "buttons", "done", "removed"},
}
# Input delivered to the app that counts as use (status "inputs=N"): presses, not motion or focus
INPUT_COUNTED = {"wl_keyboard": {"key"}, "wl_pointer": {"button", "axis", "axis_discrete", "axis_value120"},
                 "wl_touch": {"down"}, "zwp_text_input_v3": {"commit_string"},
                 "zwp_tablet_tool_v2": {"down", "button"}}
# Server-created objects for devices the old compositor had: told `removed` at hand-off. The
# tablet seat is replayed, so the new compositor announces its own.
DEVICE_REMOVED = {"zwp_tablet_v2", "zwp_tablet_tool_v2", "zwp_tablet_pad_v2"}
# Globals never shown to the app: privileged ones, and GPU buffers (the premise is that the
# framebuffer lives in the app's own memory, so it can be re-shared by fd).
SELECTION_DEVICES = {"wl_data_device": "wl_data_source",
                     "zwp_primary_selection_device_v1": "zwp_primary_selection_source_v1"}
DENY_GLOBALS = {
    "org_kde_kwin_fake_input", "zwp_input_method_manager_v2", "zwp_virtual_keyboard_manager_v1",
    "org_kde_plasma_shell", "org_kde_plasma_window_management", "zkde_screencast_unstable_v1",
    "zwp_linux_dmabuf_v1", "wl_drm", "wp_linux_drm_syncobj_manager_v1",
}

# Replay policy, per request:
#   last     its last value is state (an interface with a "last" set logs only those, pairs and
#            keyed ones)
#   keyed    its last value is state, one slot per first object argument (a manager's request
#            about several surfaces keeps one value per surface); reviewed uses of the default
#   all      every call is state, in order
#   pair     requests that undo each other share one slot (set/unset)
#   skip     never replayed: serial-bound, per-commit or one-shot actions; skip_all: whole interface
#   rebuild  object arguments the app has destroyed since (an icon set and then destroyed) are
#            built again for the replay, from their constructor and logged state, then destroyed
# Anything not listed is replayed as keyed, unless it has an argument named "serial"; the census
# shows those as GENERIC-last until reviewed. Logged state is replayed after every object exists,
# in the order it was last set.
TEXT_INPUT = {"skip_all": True}       # toolkits re-enable text input at their next keyboard enter
POLICY = {
    "wl_surface": {"last": {"set_buffer_scale", "set_buffer_transform"},
                   "skip": {"attach", "damage", "damage_buffer", "frame", "commit", "offset",
                            "set_input_region", "set_opaque_region"}},   # regions: by content, below
    "wl_region": {"all": {"add", "subtract"}},
    "wl_shm_pool": {"skip": {"resize"}},                  # current size lives in PoolData
    "xdg_wm_base": {"skip": {"pong"}},
    "xdg_surface": {"last": {"set_window_geometry"}, "skip": {"ack_configure"}},
    "xdg_toplevel": {"last": {"set_parent", "set_title", "set_app_id", "set_max_size", "set_min_size"},
                     "pair": {"set_maximized": "max", "unset_maximized": "max",
                              "set_fullscreen": "fs", "unset_fullscreen": "fs"}},
    "xdg_positioner": {"skip": {"set_parent_configure"}},
    "wl_pointer": {"skip": {"set_cursor"}},
    "wl_data_device": {"skip": {"set_selection", "start_drag"}},       # selection: tracked, below
    "wl_data_source": {"all": {"offer"}},
    "zwp_primary_selection_source_v1": {"all": {"offer"}},
    "zwp_primary_selection_device_v1": {"skip": {"set_selection"}},
    "wl_subsurface": {"pair": {"set_sync": "sync", "set_desync": "sync"},
                      "keyed": {"set_position", "place_above", "place_below"}},
    "zwp_text_input_v1": TEXT_INPUT,
    "zwp_text_input_v2": TEXT_INPUT,
    "zwp_text_input_v3": TEXT_INPUT,
    "wp_cursor_shape_device_v1": {"skip": {"set_shape"}},
    "zwp_tablet_tool_v2": {"skip": {"set_cursor"}},
    "xdg_activation_v1": {"skip": {"activate"}},
    "xdg_system_bell_v1": {"skip": {"ring"}},
    "xdg_dialog_v1": {"pair": {"set_modal": "modal", "unset_modal": "modal"}},
    "zxdg_toplevel_decoration_v1": {"pair": {"set_mode": "mode", "unset_mode": "mode"}},
    "org_kde_kwin_server_decoration": {"keyed": {"request_mode"}},
    "wp_viewport": {"keyed": {"set_source", "set_destination"}},
    "xdg_toplevel_icon_manager_v1": {"keyed": {"set_icon"}, "rebuild": {"set_icon"}},
    "xdg_toplevel_icon_v1": {"keyed": {"add_buffer", "set_name"}},
    "wp_fifo_v1": {"skip": {"set_barrier", "wait_barrier"}},                 # per commit
    "wp_commit_timer_v1": {"skip": {"set_timestamp"}},                       # per commit
    "wp_color_management_surface_v1": {"pair": {"set_image_description": "desc",
                                                "unset_image_description": "desc"}},
}
# Requests the keeper tracks itself (census label "tracked").
TRACKED = {("wl_surface", "attach"), ("wl_surface", "commit"), ("wl_surface", "set_input_region"),
           ("wl_surface", "set_opaque_region"), ("wl_data_device", "set_selection"),
           ("wl_data_device", "start_drag"), ("zwp_primary_selection_device_v1", "set_selection"),
           ("wl_shm_pool", "resize"), ("wl_fixes", "destroy_registry")}


ALL = object()      # log_key: a slot of its own, every time


def log_key(iname, msg, refvals):
    """The replay-log slot for a request, or None if it isn't logged."""
    pol, name = POLICY.get(iname, {}), msg.name
    if pol.get("skip_all") or name in pol.get("skip", ()):
        return None
    if name in pol.get("pair", {}):
        return pol["pair"][name]
    if name in pol.get("all", ()):
        return ALL
    if name in pol.get("last", ()):
        return name
    if name not in pol.get("keyed", ()) and (pol.get("last") or any(a.name == "serial" for a in msg.args)):
        return None
    target = next((v for a, v in zip(msg.args, refvals) if a.type == "object"), None)
    return (name, id(target)) if target is not None else name


def treatment(iname, msg):
    """How a request is handled, for the census."""
    if any(a.type == "new_id" for a in msg.args):
        return "ctor"
    if msg.destructor:
        return "dtor"
    if (iname, msg.name) in TRACKED:
        return "tracked"
    if iname in NONREPLAY:
        return "dropped-object"
    pol = POLICY.get(iname, {})
    if pol.get("skip_all") or msg.name in pol.get("skip", ()):
        return "skip"
    for kind in ("pair", "all", "last", "keyed"):
        if msg.name in pol.get(kind, ()):
            return kind
    if pol.get("last"):
        return "skip(not listed)"
    if any(a.name == "serial" for a in msg.args):
        return "skip(serial)"
    return "GENERIC-last"


def log(msg):
    print(f"[wl-keeper {time.time():.6f}] {msg}", flush=True)


def where(e):
    f = traceback.extract_tb(e.__traceback__)[-1]
    return f"line {f.lineno} ({f.name})"


# ---------------------------------------------------------------- protocol definitions
class Arg:
    __slots__ = ("name", "type", "iface", "nullable")

    def __init__(self, e):
        self.name, self.type = e.get("name"), e.get("type")
        self.iface = e.get("interface")
        self.nullable = e.get("allow-null") == "true"


class Msg:
    __slots__ = ("name", "opcode", "args", "destructor")

    def __init__(self, e, opcode):
        self.name, self.opcode = e.get("name"), opcode
        self.args = [Arg(a) for a in e.findall("arg")]
        self.destructor = e.get("type") == "destructor"


class Iface:
    def __init__(self, e):
        self.name, self.version = e.get("name"), int(e.get("version", "1"))
        self.requests = [Msg(m, i) for i, m in enumerate(e.findall("request"))]
        self.events = [Msg(m, i) for i, m in enumerate(e.findall("event"))]
        self.req = {m.name: m for m in self.requests}
        self.ev = {m.name: m for m in self.events}


def load_protocols(paths):
    files = []
    for p in paths:
        if os.path.isdir(p):
            files += sorted(glob.glob(os.path.join(p, "**", "*.xml"), recursive=True))
        elif os.path.isfile(p):
            files.append(p)
    ifaces = {}
    for f in files:
        try:
            root = ET.parse(f).getroot()
        except ET.ParseError:
            continue
        for e in root.iter("interface"):
            ifaces.setdefault(e.get("name"), Iface(e))   # first definition wins (core is loaded first)
    return ifaces


# ---------------------------------------------------------------- wire format
def pad4(n):
    return (n + 3) & ~3


def _rstr(p, off):
    n = struct.unpack_from("<I", p, off)[0]
    if n == 0:
        return None, off + 4
    return bytes(p[off + 4:off + 4 + n - 1]), off + 4 + pad4(n)


def _wstr(b, s):
    if s is None:
        b += struct.pack("<I", 0)
        return
    raw = s + b"\0"
    b += struct.pack("<I", len(raw)) + raw + b"\0" * (pad4(len(raw)) - len(raw))


def decode(payload, msg, fdq):
    vals, off = [], 0
    for a in msg.args:
        t = a.type
        if t in ("int", "fixed"):
            vals.append(struct.unpack_from("<i", payload, off)[0]); off += 4
        elif t in ("uint", "object") or (t == "new_id" and a.iface):
            vals.append(struct.unpack_from("<I", payload, off)[0]); off += 4
        elif t == "new_id":                                # untyped: interface, version, id
            s, off = _rstr(payload, off)
            ver, nid = struct.unpack_from("<II", payload, off); off += 8
            vals.append((s, ver, nid))
        elif t == "string":
            s, off = _rstr(payload, off)
            vals.append(s)
        elif t == "array":
            n = struct.unpack_from("<I", payload, off)[0]
            vals.append(bytes(payload[off + 4:off + 4 + n])); off += 4 + pad4(n)
        elif t == "fd":
            if not fdq:
                raise ValueError(f"{msg.name}: fd expected but none queued")
            vals.append(fdq.pop(0))
        else:
            raise ValueError(f"unknown arg type {t}")
    return vals


def encode(oid, msg, vals):
    b, fds = bytearray(), []
    for a, v in zip(msg.args, vals):
        t = a.type
        if t in ("int", "fixed"):
            b += struct.pack("<i", v)
        elif t in ("uint", "object") or (t == "new_id" and a.iface):
            b += struct.pack("<I", v or 0)
        elif t == "new_id":
            _wstr(b, v[0]); b += struct.pack("<II", v[1], v[2])
        elif t == "string":
            _wstr(b, v)
        elif t == "array":
            b += struct.pack("<I", len(v)) + v + b"\0" * (pad4(len(v)) - len(v))
        elif t == "fd":
            fds.append(v)
    return struct.pack("<II", oid, ((8 + len(b)) << 16) | msg.opcode) + bytes(b), fds


# ---------------------------------------------------------------- the overlay (control "hold LABEL")
FONTS = ("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
         "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")


def overlay_pixels(w, h, label):
    """A W x H wl_shm ARGB8888 picture (premultiplied; bytes B, G, R, A): a dark translucent tint,
    and LABEL on a darker band in the middle. Without PIL, the tint alone."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return bytes((26, 22, 18, 160)) * (w * h)
    img = Image.new("RGBA", (w, h), (18, 22, 26, 160))
    if label:
        draw = ImageDraw.Draw(img)
        size = max(12, min(28, w // 28))
        font = next((ImageFont.truetype(f, size) for f in FONTS if os.path.exists(f)), None) \
            or ImageFont.load_default(size=size)
        x0, y0, x1, y1 = draw.textbbox((0, 0), label, font=font)
        tw, th = x1 - x0, y1 - y0
        pad = size
        bx, by = max(0, (w - tw) // 2 - pad), max(0, (h - th) // 2 - pad)
        draw.rounded_rectangle((bx, by, min(w - 1, bx + tw + 2 * pad), min(h - 1, by + th + 2 * pad)),
                               radius=pad // 2, fill=(10, 12, 16, 220))
        draw.text(((w - tw) // 2 - x0, (h - th) // 2 - y0), label, font=font, fill=(255, 255, 255, 255))
    return img.tobytes("raw", "BGRa")


# ---------------------------------------------------------------- objects
class PoolData:
    """An shm pool's fd (a dup the keeper owns) and size; shared by the pool and its buffers."""

    def __init__(self, fd, size):
        self.fd, self.size, self.refs = fd, size, 0

    def ref(self):
        self.refs += 1

    def unref(self):
        self.refs -= 1
        if self.refs <= 0 and self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class FdBox:
    """A dup of an fd from an app request, kept for replay; closed when nothing refers to it."""
    __slots__ = ("fd",)

    def __init__(self, fd):
        self.fd = os.dup(fd)

    def __del__(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class Obj:
    _seq = 0

    def __init__(self, aid, iface, ver, server=False):
        Obj._seq += 1
        self.seq, self.aid, self.iface, self.ver, self.server = Obj._seq, aid, iface, ver, server
        self.up = None          # id on the current upstream (None: not there)
        self.ctor = None        # ("bind", VGlobal) | ("req", parent Obj, Msg, vals with Obj refs)
        self.log = {}           # replay log: slot -> (seq, Msg, vals with Obj refs)
        self.zombie = False     # destroyed by the app, waiting for delete_id from upstream
        self.dead = False       # can't exist upstream any more (dismissed at hand-off)
        self.x = {}             # per-interface extra state


class VGlobal:
    """A global as the app sees it; `real` is its name on the current upstream (None: absent)."""

    def __init__(self, vname, iface, version, real):
        self.vname, self.iface, self.version, self.real = vname, iface, version, real
        self.removed = False    # the app was sent global_remove; never re-used


# ---------------------------------------------------------------- one app connection
class Session:
    def __init__(self, keeper, sock, n):
        self.k, self.app, self.n = keeper, sock, n
        self.p = keeper.proto
        self.display = Obj(1, self.p["wl_display"], 1)
        self.display.up = 1
        self.objs = {1: self.display}       # app id -> Obj (what the app sees)
        self.up2obj = {}                    # upstream id -> Obj (current upstream)
        self.next_up, self.free_up = 2, []
        self.app_buf, self.app_fds = b"", []
        self.up_buf, self.up_fds = b"", []
        self.out = {}                       # sock -> [bytearray, fds, fds to close after sending]
        self.next_srv, self.free_srv = SERVER_ID_START, []
        self.vglobals, self.real_globals, self.globals_ready = [], [], False
        self.upsock, self.upidx, self.up_ok = None, None, False
        self.lost_at = None                 # time the upstream died (re-attach pending)
        self.fails = 0                      # consecutive failed re-attaches (backoff)
        self.serial = 1000000
        self.pid = None
        self.logseq = 0                     # replay-log order
        self.stats = {"handoffs": 0, "replayed": 0, "dropped": 0}
        self.census_req, self.census_ev, self.bound = {}, {}, {}
        self.kglobals, self.overlays = {}, {}   # the keeper's own globals and overlays, this upstream

    # ---- id allocation
    def alloc_up(self, o):
        uid = self.free_up.pop() if self.free_up else self.next_up
        if uid == self.next_up:
            self.next_up += 1
        o.up = uid
        self.up2obj[uid] = o
        return uid

    def unalloc_up(self, o):
        """Give back an upstream id that was never sent (ids must stay dense: a compositor
        rejects a new id past a gap)."""
        if o.up is not None and self.up2obj.get(o.up) is o:
            self.up2obj.pop(o.up)
            self.free_up.append(o.up)
        o.up = None

    def alloc_srv(self):
        if self.free_srv:
            return self.free_srv.pop()
        self.next_srv += 1
        return self.next_srv - 1

    # ---- output
    def send(self, sock, data, fds=(), owned=()):
        if sock is self.upsock and not self.up_ok:
            for fd in owned:
                os.close(fd)
            return
        q = self.out.setdefault(sock, [bytearray(), [], []])
        if fds and len(q[1]) + len(fds) > MAX_FDS_PER_SEND:
            self.flush(sock)
            q = self.out[sock]
        q[0] += data
        q[1] += list(fds)
        q[2] += list(owned)

    def flush(self, sock=None):
        for s in ([sock] if sock else list(self.out)):
            q = self.out.get(s)
            if not q or (not q[0] and not q[1]):
                continue
            self.out[s] = [bytearray(), [], []]
            if self.k.verbose and s is self.upsock:
                self.dump_up(bytes(q[0]))
            try:
                if q[1]:
                    socket.send_fds(s, [bytes(q[0])], q[1])
                else:
                    s.sendall(bytes(q[0]))
            except OSError as e:
                if s is self.upsock:
                    self.upstream_lost(f"send failed: {e}")
                else:
                    log(f"session {self.n}: send to app failed: {e}")
            for fd in q[2]:
                os.close(fd)

    def dump_up(self, buf):
        off = 0
        while off + 8 <= len(buf):
            oid, word = struct.unpack_from("<II", buf, off)
            o = self.up2obj.get(oid)
            name = o.iface.requests[word & 0xFFFF].name if o else f"op{word & 0xFFFF}"
            log(f"    => {o.iface.name if o else '?'}@{oid} (app #{o.aid if o else '?'}).{name}")
            off += word >> 16

    def to_app(self, o, evname, vals, owned=()):
        data, fds = encode(o.aid, o.iface.ev[evname], vals)
        self.send(self.app, data, fds, owned)

    def to_up(self, uid, iface, reqname, vals):
        if not self.up_ok or uid is None:
            return
        data, fds = encode(uid, iface.req[reqname], vals)
        self.send(self.upsock, data, fds)

    def delete_id_to_app(self, aid):
        if aid < SERVER_ID_START:
            self.to_app(self.display, "delete_id", [aid])

    def first(self, iface):
        return next((o for o in self.objs.values() if o.iface.name == iface and o.up is not None
                     and not o.dead and not o.zombie), None)

    # ---- upstream connection and globals
    def connect(self, idx):
        path = self.k.upstreams[idx]
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(path)
        self.upsock, self.upidx, self.up_ok, self.lost_at = s, idx, True, None
        self.attached_at = time.time()
        self.up_buf, self.up_fds = b"", []
        self.up2obj, self.next_up, self.free_up = {1: self.display}, 2, []
        self.kglobals, self.overlays = {}, {}   # gone with the previous upstream
        # the keeper's own registry on this upstream, and a sync to know when the globals are complete
        self.kreg = Obj(0, self.p["wl_registry"], 1)
        self.kreg.x["internal"] = True
        self.alloc_up(self.kreg)
        cb = Obj(0, self.p["wl_callback"], 1)
        cb.x["internal"] = True
        self.alloc_up(cb)
        self.to_up(1, self.p["wl_display"], "get_registry", [self.kreg.up])
        self.to_up(1, self.p["wl_display"], "sync", [cb.up])
        self.flush(s)
        self.real_globals, self.globals_ready = [], False
        s.settimeout(5)
        while not cb.x.get("done"):
            if not self.read_up():
                self.up_ok = False
                raise OSError(f"upstream {path} closed during the registry handshake")
        s.settimeout(None)
        self.k.sel.register(s, selectors.EVENT_READ, ("up", self))
        self.map_globals()
        self.globals_ready = True

    @staticmethod
    def offered(iface, protos):
        return iface in protos and iface not in DENY_GLOBALS

    def map_globals(self):
        """Match the app's globals to this upstream's, by interface and order. One the upstream
        lacks (an output it doesn't have) is removed from the app; one it has extra is announced."""
        known = [(name, iface, ver) for name, iface, ver in self.real_globals if self.offered(iface, self.p)]
        if not self.vglobals:                   # first upstream: these become the app's globals
            self.vglobals = [VGlobal(i + 1, iface, ver, name) for i, (name, iface, ver) in enumerate(known)]
            return
        by_iface = {}
        for name, iface, ver in known:
            by_iface.setdefault(iface, []).append((name, ver))
        for vg in self.vglobals:
            if vg.removed:
                continue
            cands = by_iface.get(vg.iface)
            if cands:
                vg.real = cands.pop(0)[0]
            else:
                self.retract(vg, "missing on")
        for iface, rest in by_iface.items():
            for name, ver in rest:
                self.add_global(name, iface, ver)

    def add_global(self, name, iface, ver):
        vg = VGlobal(max((g.vname for g in self.vglobals), default=0) + 1, iface, ver, name)
        self.vglobals.append(vg)
        for r in self.registries():
            self.to_app(r, "global", [vg.vname, iface.encode(), min(ver, self.p[iface].version)])
        log(f"session {self.n}: global {iface} (name {vg.vname}) announced from upstream {self.upidx}")

    def retract(self, vg, why):
        vg.real, vg.removed = None, True
        for r in self.registries():
            self.to_app(r, "global_remove", [vg.vname])
        log(f"session {self.n}: global {vg.iface} (name {vg.vname}) removed: {why} upstream {self.upidx}")

    def registries(self):
        return [o for o in self.objs.values() if o.x.get("virtual")]

    def upstream_lost(self, why):
        if not self.up_ok:
            return
        if time.time() - getattr(self, "attached_at", 0) < 2:
            self.fails += 1                 # lost right after attaching: likely our replay
        else:
            self.fails = 0
        self.up_ok, self.lost_at = False, time.time()
        self.unregister_up()
        log(f"session {self.n}: upstream {self.upidx} lost ({why}); re-attaching")

    def unregister_up(self):
        if self.upsock is not None:
            try:
                self.k.sel.unregister(self.upsock)
            except (KeyError, ValueError):
                pass

    def close_up(self):
        self.unregister_up()
        if self.upsock is not None:
            self.out.pop(self.upsock, None)
            self.upsock.close()
        self.upsock, self.up_ok = None, False

    # ---- reading
    def read_up(self):
        try:
            data, fds, _, _ = socket.recv_fds(self.upsock, 65536, 64)
        except OSError:
            data, fds = b"", []
        if not data:
            return False
        self.up_fds += fds
        self.up_buf += data
        while len(self.up_buf) >= 8 and self.up_ok:
            oid, word = struct.unpack_from("<II", self.up_buf, 0)
            size = word >> 16
            if len(self.up_buf) < size:
                break
            payload, self.up_buf = self.up_buf[8:size], self.up_buf[size:]
            self.on_event(oid, word & 0xFFFF, payload)
        self.flush()
        return True

    def read_app(self):
        try:
            data, fds, _, _ = socket.recv_fds(self.app, 65536, 64)
        except OSError:
            data, fds = b"", []
        if not data:
            return False
        self.app_fds += fds
        self.app_buf += data
        while len(self.app_buf) >= 8:
            oid, word = struct.unpack_from("<II", self.app_buf, 0)
            size = word >> 16
            if len(self.app_buf) < size:
                break
            payload, self.app_buf = self.app_buf[8:size], self.app_buf[size:]
            self.on_request(oid, word & 0xFFFF, payload)
        self.flush()
        return True

    # ---- app -> upstream
    def on_request(self, aid, opcode, payload):
        o = self.objs.get(aid)
        if o is None:
            log(f"session {self.n}: request on unknown object {aid}, dropped")
            return
        msg = o.iface.requests[opcode]
        vals = decode(payload, msg, self.app_fds)
        fdvals = [v for a, v in zip(msg.args, vals) if a.type == "fd"]
        iname = o.iface.name
        ck = (iname, msg.name)
        self.census_req[ck] = self.census_req.get(ck, 0) + 1
        if self.k.verbose:
            log(f"  -> {iname}#{aid}.{msg.name}")

        # wl_display.get_registry and wl_registry are served by the keeper itself
        if iname == "wl_display" and msg.name == "get_registry":
            r = Obj(vals[0], self.p["wl_registry"], 1)
            r.x["virtual"] = True
            self.objs[r.aid] = r
            for vg in self.vglobals:
                if vg.real is not None:
                    self.to_app(r, "global", [vg.vname, vg.iface.encode(), min(vg.version, self.p[vg.iface].version)])
            return
        if iname == "wl_fixes" and msg.name == "destroy_registry":
            r = self.objs.get(vals[0])                  # one of the keeper's own registries
            if r is not None and r.x.get("virtual"):
                self.objs.pop(r.aid)
                self.delete_id_to_app(r.aid)
            return
        if iname == "wl_registry":
            vname, (ifn, ver, nid) = vals[0], vals[1]
            vg = next((g for g in self.vglobals if g.vname == vname), None)
            n = Obj(nid, self.p[ifn.decode()], ver)
            n.ctor = ("bind", vg)
            self.bound[n.iface.name] = max(ver, self.bound.get(n.iface.name, 0))
            self.objs[nid] = n
            if vg is None or vg.real is None:
                n.dead = True
                return
            self.alloc_up(n)
            self.to_up(self.kreg.up, self.kreg.iface, "bind", [vg.real, (ifn, ver, n.up)])
            return

        # requests on objects that can't reach the upstream: keep the app's view consistent
        if o.dead:
            for fd in fdvals:
                os.close(fd)
            for a, v in zip(msg.args, vals):
                if a.type == "new_id" and a.iface:          # its children are dead too
                    c = Obj(v, self.p[a.iface], o.ver)
                    c.dead = True
                    self.objs[v] = c
            if msg.destructor:
                self.objs.pop(aid, None)
                self.delete_id_to_app(aid)
            self.stats["dropped"] += 1
            return

        if iname == "xdg_surface" and msg.name == "ack_configure":
            serials = o.x.setdefault("serials", [])
            if vals[0] not in serials:
                return                                       # from a previous compositor, or already acked
            del serials[:serials.index(vals[0]) + 1]

        # upstream args; new ids get upstream ids
        upvals, refvals, created = [], [], None
        for a, v in zip(msg.args, vals):
            if a.type == "new_id" and a.iface:
                c = Obj(v, self.p[a.iface], o.ver)
                self.objs[v] = c
                created = c
                upvals.append(self.alloc_up(c))
                refvals.append(c)
            elif a.type == "object":
                r = self.objs.get(v) if v else None
                if v and (r is None or r.dead):
                    if not a.nullable:
                        log(f"session {self.n}: {iname}.{msg.name} refers to a dead object, dropped")
                        for fd in fdvals:
                            os.close(fd)
                        if created:
                            created.dead = True
                            self.unalloc_up(created)
                        return
                    r = None
                upvals.append(r.up if r else 0)
                refvals.append(r)
            elif a.type == "fd":
                upvals.append(v)
                refvals.append(FdBox(v))      # the app's fd is closed once forwarded; this dup
            else:                             # lives as long as a record of the request does
                upvals.append(v)
                refvals.append(v)
        if created:
            created.ctor = ("req", o, msg, refvals)
        self.track_request(o, msg, refvals, created)
        if iname == "wl_surface" and msg.name == "attach" and o.x.get("hold") and upvals[0]:
            # the new compositor hasn't configured this window yet, and a buffer now is a protocol
            # error; the app's frame is recorded and shown with the auto-ack (track_event)
            upvals[0] = 0
        if self.up_ok and o.up is not None:
            data, fds = encode(o.up, msg, upvals)
            self.send(self.upsock, data, fds, owned=fds)  # the app's fds are closed once forwarded
            if self.k.overlay is not None and iname == "wl_surface" and msg.name == "commit" \
                    and o.x.get("role") == "toplevel":
                ov = self.overlays.get(id(o))
                if (ov["box"] if ov else None) != self.toplevel_box(o):
                    self.overlay_sync()                   # a window mapped, resized or unmapped under the overlay
        else:                                             # detached: state is logged for the re-attach
            for fd in fdvals:
                os.close(fd)
        if msg.destructor:
            self.objs.pop(aid, None)
            self.release_obj(o)
            self.forget(o)
            if o.server:                                  # server ids get no delete_id
                self.up2obj.pop(o.up, None)
                self.free_srv.append(aid)
            elif self.up_ok:
                o.zombie = True                           # until upstream's delete_id
            else:
                self.delete_id_to_app(aid)

    def track_request(self, o, msg, refvals, created):
        iname, name = o.iface.name, msg.name
        if iname == "wl_shm" and name == "create_pool":
            pd = PoolData(os.dup(refvals[1].fd), refvals[2])
            refvals[1] = None                                # replay uses the pool's own dup
            pd.ref()
            created.x["pool"] = pd
        elif iname == "wl_shm_pool":
            pd = o.x["pool"]
            if name == "resize":
                pd.size = refvals[0]
            elif name == "create_buffer":
                pd.ref()
                created.x["pool"] = pd
                created.x["buf"] = refvals[1:]               # offset, width, height, stride, format
        elif iname == "wl_surface":
            if name == "attach":
                o.x["pending"] = refvals[0]                   # Obj or None
            elif name == "commit" and "pending" in o.x:
                b, prev = o.x.pop("pending"), o.x.get("committed")
                o.x["committed"] = b
                if b is not None:
                    b.x["busy"] = True
                if (o.x.get("hold") and prev is not None and prev is not b and prev.x.get("busy")
                        and self.objs.get(prev.aid) is prev and not prev.zombie):
                    # held for the new compositor's configure: it never saw prev (attaches are
                    # nulled, and the auto-ack shows the latest buffer), so release it here.
                    # Chromium waits for the previous frame's buffer before it draws again.
                    self.to_app(prev, "release", [])
                    prev.x["busy"] = False
            elif name in ("set_input_region", "set_opaque_region"):
                r = refvals[0]
                o.x.setdefault("regions", {})[name] = [(m, v) for _, m, v in sorted(r.log.values(), key=lambda e: e[0])] if r else None
        elif iname == "xdg_wm_base" and name == "get_xdg_surface":
            created.x["surface"] = refvals[1]
            refvals[1].x["xdg"] = created                 # (the overlay finds a window's geometry)
        elif iname == "xdg_surface" and name in ("get_toplevel", "get_popup"):
            surf = o.x.get("surface")
            if surf:
                surf.x["role"] = name[4:]
            created.x["xdg_surface"] = o
        elif iname == "wl_subcompositor" and name == "get_subsurface":
            refvals[1].x["role"] = "subsurface"
        elif name == "set_selection" and iname in SELECTION_DEVICES:
            o.x["selection"] = refvals[0]                    # Obj or None
            o.x.pop("reassert", None)
        elif iname == "xdg_activation_token_v1" and name == "commit":
            o.x["committed"] = True
        elif iname in ("xdg_surface", "xdg_toplevel") and msg.destructor:
            xs = o if iname == "xdg_surface" else o.ctor[1]
            if xs.x.get("surface") is not None:
                xs.x["surface"].x.pop("hold", None)
        if created is not None or msg.destructor or iname in NONREPLAY:
            return          # (a NONREPLAY record would also hold fds open: a paste pipe never hits EOF)
        key = log_key(iname, msg, refvals)
        if key is None:
            return
        self.logseq += 1
        if key is ALL:
            key = ("all", self.logseq)
        o.log[key] = (self.logseq, msg, refvals)

    def forget(self, o):
        if o.iface.name in SELECTION_DEVICES.values():
            for d in self.objs.values():
                if d.x.get("selection") is o:
                    d.x["selection"] = None
                if d.x.get("reassert") is o:
                    d.x.pop("reassert")

    def release_obj(self, o):
        pd = o.x.pop("pool", None)
        if pd:
            pd.unref()

    # ---- upstream -> app
    def on_event(self, uid, opcode, payload):
        o = self.up2obj.get(uid)
        if o is None:
            log(f"session {self.n}: event for unknown upstream object {uid}, dropped")
            return
        msg = o.iface.events[opcode]
        vals = decode(payload, msg, self.up_fds)
        fdvals = [v for a, v in zip(msg.args, vals) if a.type == "fd"]
        iname = o.iface.name
        if o.x.get("internal"):
            for fd in fdvals:
                os.close(fd)
            self.on_internal_event(o, msg, vals)
            return
        if iname == "wl_display":
            if msg.name == "delete_id":
                d = self.up2obj.pop(vals[0], None)
                self.free_up.append(vals[0])
                if d is None or d.x.get("internal"):
                    return
                d.up = None
                if self.objs.get(d.aid) is d:
                    self.objs.pop(d.aid)
                    self.release_obj(d)
                self.delete_id_to_app(d.aid)
                return
            if msg.name == "error":
                eo = self.up2obj.get(vals[0])
                log(f"session {self.n}: PROTOCOL ERROR from upstream {self.upidx}: "
                    f"{eo.iface.name if eo else '?'}#{eo.aid if eo else vals[0]} code {vals[1]}: {vals[2]}")
                self.upstream_lost("protocol error")      # not forwarded: the app lives on
                return
        if o.zombie:
            for fd in fdvals:
                os.close(fd)
            return
        ck = (iname, msg.name)
        self.census_ev[ck] = self.census_ev.get(ck, 0) + 1
        appvals = []
        for a, v in zip(msg.args, vals):
            if a.type == "new_id":
                n = Obj(self.alloc_srv(), self.p[a.iface], o.ver, server=True)
                n.up = v
                self.up2obj[v] = n
                self.objs[n.aid] = n
                appvals.append(n.aid)
            elif a.type == "object":
                r = self.up2obj.get(v) if v else None
                if v and (r is None or r.zombie or r.x.get("internal")):   # (the keeper's own: not the app's)
                    if not a.nullable:
                        for fd in fdvals:
                            os.close(fd)
                        return                             # about something the app destroyed
                    r = None
                appvals.append(r.aid if r else 0)
            else:
                appvals.append(v)
        self.track_event(o, msg, vals, appvals)
        if self.k.held and msg.name not in HELD_INPUT.get(iname, {msg.name}):
            for fd in fdvals:
                os.close(fd)
            return                                    # input held; the focus is still followed
        if self.k.held and iname == "xdg_toplevel" and msg.name == "close":
            log(f"session {self.n}: a close of xdg_toplevel#{o.aid} while held, dropped")
            return                                    # the human's, on a held app
        if msg.name in INPUT_COUNTED.get(iname, ()):
            self.k.inputs += 1
        if self.k.verbose:
            log(f"  <- {iname}#{o.aid}.{msg.name}")
        self.to_app(o, msg.name, appvals, owned=fdvals)

    def track_event(self, o, msg, vals, appvals):
        iname, name = o.iface.name, msg.name
        if iname == "xdg_surface" and name == "configure":
            if o.x.pop("autoack", False):
                # first configure after a hand-off: show the last picture right away
                self.to_up(o.up, o.iface, "ack_configure", [vals[0]])
                surf = o.x.get("surface")
                if surf is not None and surf.up is not None:
                    surf.x.pop("hold", None)
                    self.reattach(surf)
                    self.to_up(surf.up, surf.iface, "commit", [])
                    if self.k.overlay is not None:
                        self.overlay_sync()               # back over the window, on this compositor
            else:
                o.x.setdefault("serials", []).append(vals[0])
        elif iname == "wl_buffer" and name == "release":
            o.x["busy"] = False
        elif iname in SELECTION_DEVICES.values() and name == "cancelled":
            for d in self.objs.values():
                if d.iface.name in SELECTION_DEVICES and d.x.get("selection") is o:
                    d.x["selection"] = None
                    d.x.pop("reassert", None)
        elif iname in ("wl_keyboard", "wl_pointer"):
            if name == "enter":
                o.x["focus"] = self.objs.get(appvals[1])
                if iname == "wl_keyboard":
                    self.reassert_selection(vals[0])
            elif name == "leave":
                o.x["focus"] = None
        elif iname == "wl_callback" and name == "done":
            o.x["fired"] = True
        elif iname == "wp_presentation_feedback" and name in ("presented", "discarded"):
            o.x["fired"] = True
        elif iname == "xdg_activation_token_v1" and name == "done":
            o.x["fired"] = True
        elif iname == "wl_data_device" and name in ("enter", "leave", "drop"):
            o.x["dnd"] = name == "enter"                       # a drag over the app's surface

    def hold_input(self):
        """The app loses keyboard and pointer focus, and touches are cancelled (control "hold")."""
        for o in [o for o in self.objs.values() if not o.zombie and not o.dead]:
            f = o.x.get("focus")
            if o.iface.name in ("wl_keyboard", "wl_pointer") and f is not None and self.objs.get(f.aid) is f:
                self.serial += 1
                self.to_app(o, "leave", [self.serial, f.aid])
            elif o.iface.name == "wl_touch":
                self.to_app(o, "cancel", [])
        self.flush(self.app)

    def release_input(self):
        """Focus back where the compositor has it now (control "release")."""
        for o in [o for o in self.objs.values() if not o.zombie and not o.dead]:
            f = o.x.get("focus")
            if f is None or self.objs.get(f.aid) is not f or f.dead:
                continue
            self.serial += 1
            if o.iface.name == "wl_keyboard":
                self.to_app(o, "enter", [self.serial, f.aid, b""])
                self.to_app(o, "modifiers", [self.serial, 0, 0, 0, 0])
            elif o.iface.name == "wl_pointer":
                self.to_app(o, "enter", [self.serial, f.aid, 0, 0])
                if o.ver >= 5:
                    self.to_app(o, "frame", [])
        self.flush(self.app)

    # ---- the overlay (control "hold LABEL"): the keeper's own subsurface above each toplevel
    def kglobal(self, iface):
        """A global of this upstream, bound by the keeper itself (once)."""
        o = self.kglobals.get(iface)
        if o is None:
            g = next((g for g in self.real_globals if g[1] == iface), None)
            if g is None or iface not in self.p:
                return None
            o = Obj(0, self.p[iface], min(g[2], self.p[iface].version))
            o.x["internal"] = True
            self.alloc_up(o)
            self.to_up(self.kreg.up, self.kreg.iface, "bind", [g[0], (iface.encode(), o.ver, o.up)])
            self.kglobals[iface] = o
        return o

    def toplevel_box(self, surf):
        """A mapped toplevel's box (x, y, w, h): its window geometry, else its buffer (at its scale);
        None for anything else, or a window not yet configured on this upstream."""
        xs = surf.x.get("xdg")
        if (xs is None or self.objs.get(xs.aid) is not xs or self.objs.get(surf.aid) is not surf
                or surf.x.get("role") != "toplevel" or surf.x.get("hold") or surf.up is None or xs.up is None):
            return None
        buf = surf.x.get("committed")
        if buf is None or "buf" not in buf.x:
            return None
        _, bw, bh, _, _ = buf.x["buf"]
        scale = max(1, (surf.log.get("set_buffer_scale") or (0, None, [1]))[2][0] or 1)
        geo = xs.log.get("set_window_geometry")
        box = tuple(geo[2]) if geo else (0, 0, bw // scale, bh // scale)
        return box if box[2] > 0 and box[3] > 0 else None

    def toplevels(self):
        """The app's mapped toplevels on this upstream: {id(wl_surface): (wl_surface, box)}."""
        out = {}
        for o in list(self.objs.values()):
            if o.iface.name == "wl_surface" and o.x.get("role") == "toplevel":
                box = self.toplevel_box(o)
                if box:
                    out[id(o)] = (o, box)
        return out

    def overlay_sync(self):
        """With the overlay on: one over each mapped toplevel, made again when its box or the label
        changes; with it off, none."""
        if not self.up_ok:
            return
        want = self.toplevels() if self.k.overlay is not None else {}
        for key, ov in list(self.overlays.items()):
            if (key not in want or ov["parent"] is not want[key][0] or ov["box"] != want[key][1]
                    or ov["label"] != self.k.overlay):
                self.overlay_drop(ov)
                del self.overlays[key]
        for key, (surf, box) in want.items():
            if key not in self.overlays:
                try:
                    self.overlays[key] = self.overlay_make(surf, box, self.k.overlay)
                except Exception as e:  # noqa: BLE001 - no overlay rather than a broken session
                    log(f"session {self.n}: overlay over {surf.iface.name}#{surf.aid} failed: {e!r}")
        self.flush(self.upsock)

    def overlay_make(self, parent, box, label):
        comp, subc, shm = (self.kglobal(i) for i in ("wl_compositor", "wl_subcompositor", "wl_shm"))
        if None in (comp, subc, shm):
            raise RuntimeError("the compositor lacks wl_compositor, wl_subcompositor or wl_shm")
        x, y, w, h = box

        def own(iface, ver):
            o = Obj(0, self.p[iface], ver)
            o.x["internal"] = True
            self.alloc_up(o)
            return o
        pixels = overlay_pixels(w, h, label)
        fd = os.memfd_create("gm-overlay", os.MFD_CLOEXEC)
        view = memoryview(pixels)
        while view:
            view = view[os.write(fd, view):]
        pool, buf = own("wl_shm_pool", shm.ver), own("wl_buffer", 1)
        data, fds = encode(shm.up, shm.iface.req["create_pool"], [pool.up, fd, len(pixels)])
        self.send(self.upsock, data, fds, owned=[fd])
        self.to_up(pool.up, pool.iface, "create_buffer", [buf.up, 0, w, h, w * 4, 0])   # 0: ARGB8888
        self.to_up(pool.up, pool.iface, "destroy", [])
        surf, region = own("wl_surface", comp.ver), own("wl_region", comp.ver)
        self.to_up(comp.up, comp.iface, "create_surface", [surf.up])
        self.to_up(comp.up, comp.iface, "create_region", [region.up])
        self.to_up(surf.up, surf.iface, "set_input_region", [region.up])   # empty: the pointer passes through
        self.to_up(region.up, region.iface, "destroy", [])
        sub = own("wl_subsurface", subc.ver)
        self.to_up(subc.up, subc.iface, "get_subsurface", [sub.up, surf.up, parent.up])
        self.to_up(sub.up, sub.iface, "set_position", [x, y])
        self.to_up(sub.up, sub.iface, "set_desync", [])
        self.to_up(surf.up, surf.iface, "attach", [buf.up, 0, 0])
        self.to_up(surf.up, surf.iface, "damage", [0, 0, w, h])
        self.to_up(surf.up, surf.iface, "commit", [])
        # the parent's commit puts the subsurface in place now, not at the app's next frame (an idle
        # app may not draw for long); it carries nothing new of the app's
        self.to_up(parent.up, parent.iface, "commit", [])
        log(f"session {self.n}: overlay over {parent.iface.name}#{parent.aid} at {box}")
        return {"parent": parent, "surface": surf, "sub": sub, "buffer": buf, "box": box, "label": label}

    def overlay_drop(self, ov):
        for k in ("sub", "surface", "buffer"):          # a subsurface's destroy unmaps it at once
            o = ov[k]
            if o.up is not None and self.up2obj.get(o.up) is o:
                self.to_up(o.up, o.iface, "destroy", [])

    def reassert_selection(self, serial):
        for d in self.objs.values():
            src = d.x.pop("reassert", None)
            if (src is not None and d.up is not None and src.up is not None and not src.dead
                    and self.objs.get(src.aid) is src):
                self.to_up(d.up, d.iface, "set_selection", [src.up, serial])
                log(f"session {self.n}: {d.iface.name}#{d.aid}: selection re-asserted on upstream {self.upidx}")

    def on_internal_event(self, o, msg, vals):
        if o.iface.name == "wl_registry":
            if msg.name == "global":
                g = (vals[0], vals[1].decode(), vals[2])
                self.real_globals.append(g)
                if self.globals_ready and self.offered(g[1], self.p):     # hotplug on this upstream
                    self.add_global(*g)
            elif msg.name == "global_remove":
                self.real_globals = [g for g in self.real_globals if g[0] != vals[0]]
                vg = next((g for g in self.vglobals if g.real == vals[0] and not g.removed), None)
                if vg is not None and self.globals_ready:
                    self.retract(vg, "removed by")
        elif o.iface.name == "wl_callback" and msg.name == "done":
            o.x["done"] = True

    # ---- hand-off
    def handoff(self, idx):
        t0 = time.time()
        shown = self.release_app_state()
        self.close_up()
        for o in list(self.up2obj.values()):
            if o.zombie and not o.server:                 # its delete_id would have come from the old upstream
                self.delete_id_to_app(o.aid)
            o.up = None
        for o in self.objs.values():
            o.up = None
        self.display.up = 1
        self.connect(idx)
        n_replayed, n_dead = self.replay(shown)
        self.flush()
        self.stats["handoffs"] += 1
        ms = (time.time() - t0) * 1000
        log(f"session {self.n}: now on upstream {idx}: replayed {n_replayed} objects, dropped {n_dead}, {ms:.1f} ms")
        return ms

    def release_app_state(self):
        """Tell the app to let go of everything that can't follow it. Returns the buffers that
        will be shown again on the new upstream (they stay busy)."""
        live = [o for o in self.objs.values() if not o.zombie and not o.dead]
        owned = {id(o.x["selection"]) for o in live if o.iface.name in SELECTION_DEVICES
                 and o.x.get("selection") is not None}
        shown = {id(o.x["committed"]) for o in live if o.iface.name == "wl_surface"
                 and o.x.get("role") in ("toplevel", "subsurface") and o.x.get("committed") is not None}
        for o in live:
            iname = o.iface.name
            if iname in ("wl_keyboard", "wl_pointer") and o.x.get("focus") is not None:
                f = o.x["focus"]
                if self.objs.get(f.aid) is f and not f.dead and not self.k.held:   # held: already left
                    self.serial += 1
                    self.to_app(o, "leave", [self.serial, f.aid])
                o.x["focus"] = None
            elif iname == "xdg_popup":
                self.to_app(o, "popup_done", [])
            elif iname in ("wl_callback", "wp_presentation_feedback"):
                # one-shot objects the old compositor would have fired and deleted
                if not o.x.get("fired"):
                    if iname == "wl_callback":
                        self.to_app(o, "done", [int(time.time() * 1000) & 0xFFFFFFFF])
                    else:
                        self.to_app(o, "discarded", [])
                self.objs.pop(o.aid, None)
                self.delete_id_to_app(o.aid)
                continue
            elif iname == "xdg_activation_token_v1" and o.x.get("committed") and not o.x.get("fired"):
                self.to_app(o, "done", [b"gm-keeper-stale-token"])   # any token: activation just fails
                o.x["fired"] = True
            elif iname in DEVICE_REMOVED and o.server:
                self.to_app(o, "removed", [])
            elif iname == "wl_buffer" and o.x.get("busy") and id(o) not in shown:
                self.to_app(o, "release", [])
                o.x["busy"] = False
            elif iname in SELECTION_DEVICES.values() and id(o) not in owned:
                self.to_app(o, "cancelled", [])
                o.dead = True
            elif iname in SELECTION_DEVICES:
                if o.x.pop("dnd", False):
                    self.to_app(o, "leave", [])           # a drag over the app ends; its offer dies
                self.to_app(o, "selection", [0])          # incoming offers die with the old upstream
                if o.x.get("selection") is not None:
                    o.x["reassert"] = o.x["selection"]
            elif iname == "xdg_surface":
                o.x["serials"] = []
            elif iname == "wl_surface":
                o.x.pop("hold", None)
            if o.server or iname in NONREPLAY:
                o.dead = True
        self.flush(self.app)
        return shown

    def replay(self, shown):
        """Phase 1: every live object, in creation order. Phase 2: the state they logged, in the
        order it was last set, so a request naming a later object finds it there. Phase 3: commit."""
        n_ok = n_dead = 0
        live = sorted((o for o in self.objs.values() if o.aid != 1 and not o.zombie and not o.dead
                       and not o.x.get("virtual")), key=lambda o: o.seq)
        for o in live:
            if self.replay_obj(o):
                n_ok += 1
            else:
                o.dead = True
                n_dead += 1
        # an xdg_surface's state is only valid with a role (KWin: not_constructed); a popup's
        # xdg_surface has none any more
        roled = {id(o.ctor[1]) for o in live if o.iface.name == "xdg_toplevel" and o.up is not None}
        entries = sorted((seq, key, o, msg, refvals) for o in live if o.up is not None and not o.dead
                         and (o.iface.name != "xdg_surface" or id(o) in roled)
                         for key, (seq, msg, refvals) in o.log.items())
        for seq, key, o, msg, refvals in entries:
            tmps = []
            if msg.name in POLICY.get(o.iface.name, {}).get("rebuild", ()):
                refvals = list(refvals)
                for i, (a, v) in enumerate(zip(msg.args, refvals)):
                    if a.type == "object" and v is not None and not self.alive(v):
                        t = self.rebuild(v)
                        if t is not None:
                            refvals[i] = t
                            tmps.append(t)
            upvals = self._upvals(msg, refvals)
            if upvals is None:
                o.log.pop(key, None)                      # it names an object that is gone for good
            else:
                data, fds = encode(o.up, msg, upvals)
                self.send(self.upsock, data, fds)
            for t in tmps:
                d = next((m for m in t.iface.requests if m.destructor and not m.args), None)
                if d is not None:
                    self.to_up(t.up, t.iface, d.name, [])
        for o in live:
            if o.iface.name == "wl_surface" and o.up is not None:
                self.replay_regions(o)
        # subsurfaces get their last buffer back now; toplevels commit empty to get a configure,
        # and get theirs back when it comes (track_event, autoack)
        for o in live:
            if o.iface.name != "wl_surface" or o.up is None:
                continue
            if o.x.get("role") == "subsurface":
                self.reattach(o)
                self.to_up(o.up, o.iface, "commit", [])
            elif o.x.get("role") == "toplevel":
                xs = next((x for x in live if x.iface.name == "xdg_surface" and x.x.get("surface") is o
                           and x.up is not None), None)
                if xs is not None:
                    xs.x["autoack"] = True
                    o.x["hold"] = True
                self.to_up(o.up, o.iface, "commit", [])
        self.stats["replayed"] += n_ok
        return n_ok, n_dead

    def reattach(self, surf):
        b = surf.x.get("committed")
        if b is None or b.up is None or b.dead:
            return
        self.to_up(surf.up, surf.iface, "attach", [b.up, 0, 0])
        dmg = "damage_buffer" if surf.ver >= 4 else "damage"
        self.to_up(surf.up, surf.iface, dmg, [0, 0, 0x7FFFFFFF, 0x7FFFFFFF])
        b.x["busy"] = True

    def _upvals(self, msg, refvals, target=None):
        """Upstream values for a logged request, or None if a required object is gone. The new
        id (if any) is only allocated once the request is known to be sent."""
        out, nid_at = [], None
        for a, v in zip(msg.args, refvals):
            if a.type == "new_id" and a.iface:
                nid_at = len(out)
                out.append(None)
            elif a.type == "object":
                # anything not alive now (destroyed since it was logged, or dismissed) is null;
                # the keeper's temporary objects (rebuilt for this replay) are alive
                if v is not None and v.x.get("internal") and v.up is not None:
                    out.append(v.up)
                elif v is None or v.up is None or v.dead or self.objs.get(v.aid) is not v:
                    if v is not None and not a.nullable:
                        return None
                    out.append(0)
                else:
                    out.append(v.up)
            elif a.type == "fd":
                out.append(v.fd if isinstance(v, FdBox) else v)
            else:
                out.append(v)
        if nid_at is not None:
            out[nid_at] = self.alloc_up(target)
        return out

    def replay_obj(self, o):
        if o.iface.name in NONREPLAY or o.server or o.ctor is None:
            return False
        if o.ctor[0] == "bind":
            vg = o.ctor[1]
            if vg is None or vg.real is None:
                return False
            self.alloc_up(o)
            self.to_up(self.kreg.up, self.kreg.iface, "bind", [vg.real, (o.iface.name.encode(), o.ver, o.up)])
        else:
            _, parent, msg, refvals = o.ctor
            pname = parent.iface.name
            gone = parent.zombie or parent.dead or parent.up is None or self.objs.get(parent.aid) is not parent
            if pname == "wl_shm_pool" and msg.name == "create_buffer" and gone:
                if not self.replay_orphan_buffer(o):
                    return False
            elif gone and msg.destructor:
                # made by a builder that the same request destroyed (creator.create(new desc)):
                # build the builder again, from its own constructor and logged state
                tmp = self.rebuild(parent)
                upvals = self._upvals(msg, refvals, target=o) if tmp is not None else None
                if upvals is None:
                    return False
                data, fds = encode(tmp.up, msg, upvals)
                self.send(self.upsock, data, fds)
            else:
                if parent.up is None or parent.dead or parent.zombie:
                    return False
                if pname == "wl_shm" and msg.name == "create_pool":
                    pd = o.x.get("pool")
                    if pd is None or pd.fd < 0:
                        return False
                    refvals = [refvals[0], pd.fd, pd.size]
                upvals = self._upvals(msg, refvals, target=o)
                if upvals is None:
                    return False
                data, fds = encode(parent.up, msg, upvals)
                self.send(self.upsock, data, fds)
        return True

    def alive(self, o):
        return o.up is not None and not o.dead and not o.zombie and self.objs.get(o.aid) is o

    def rebuild(self, b):
        """A temporary upstream copy of builder object b, which the app has destroyed. Its own
        parent must be live. Returns the temporary Obj, or None."""
        if b.ctor is None or b.ctor[0] != "req":
            return None
        _, gp, gmsg, grefs = b.ctor
        if gp.up is None or gp.dead or gp.zombie or self.objs.get(gp.aid) is not gp:
            return None
        tmp = Obj(0, b.iface, b.ver)
        tmp.x["internal"] = True
        upvals = self._upvals(gmsg, grefs, target=tmp)
        if upvals is None:
            return None
        data, fds = encode(gp.up, gmsg, upvals)
        self.send(self.upsock, data, fds)
        for _, msg, refvals in sorted(b.log.values(), key=lambda e: e[0]):
            u = self._upvals(msg, refvals)
            if u is not None:
                data, fds = encode(tmp.up, msg, u)
                self.send(self.upsock, data, fds)
        self.stats["rebuilt"] = self.stats.get("rebuilt", 0) + 1
        return tmp

    def replay_orphan_buffer(self, o):
        """A buffer whose pool the app already destroyed (GTK does this right after
        create_buffer): make a temporary pool from the fd the keeper kept."""
        pd = o.x.get("pool")
        shm = self.first("wl_shm")
        if pd is None or pd.fd < 0 or shm is None:
            return False
        tmp = Obj(0, self.p["wl_shm_pool"], shm.ver)
        tmp.x["internal"] = True
        self.alloc_up(tmp)
        self.to_up(shm.up, shm.iface, "create_pool", [tmp.up, pd.fd, pd.size])
        self.alloc_up(o)
        self.to_up(tmp.up, tmp.iface, "create_buffer", [o.up] + list(o.x["buf"]))
        self.to_up(tmp.up, tmp.iface, "destroy", [])
        return True

    def replay_regions(self, surf):
        comp = self.first("wl_compositor")
        for req, ops in surf.x.get("regions", {}).items():
            if ops is None:
                self.to_up(surf.up, surf.iface, req, [0])
                continue
            if comp is None:
                continue
            r = Obj(0, self.p["wl_region"], 1)
            r.x["internal"] = True
            self.alloc_up(r)
            self.to_up(comp.up, comp.iface, "create_region", [r.up])
            for msg, vals in ops:
                data, fds = encode(r.up, msg, vals)
                self.send(self.upsock, data, fds)
            self.to_up(surf.up, surf.iface, req, [r.up])
            self.to_up(r.up, r.iface, "destroy", [])

    def census(self):
        """What the app used: bound globals, and every request (with how the keeper replays it)
        and event seen, with counts."""
        try:
            comm = open(f"/proc/{self.pid}/comm").read().strip()
        except OSError:
            comm = "?"
        req = {f"{i}.{m}": [treatment(i, self.p[i].req[m]), n] for (i, m), n in sorted(self.census_req.items())}
        ev = {f"{i}.{m}": n for (i, m), n in sorted(self.census_ev.items())}
        return {"session": self.n, "pid": self.pid, "comm": comm, "bound": dict(sorted(self.bound.items())),
                "requests": req, "events": ev, "stats": self.stats}

    def close(self):
        for s, registered in ((self.app, True), (self.upsock, self.up_ok)):
            if s is None:
                continue
            if registered:
                try:
                    self.k.sel.unregister(s)
                except (KeyError, ValueError):
                    pass
            s.close()
        for o in list(self.objs.values()) + list(self.up2obj.values()):
            self.release_obj(o)


# ---------------------------------------------------------------- the keeper
class Keeper:
    def __init__(self, a):
        self.upstreams, self.cur, self.verbose = a.upstreams, 0, a.verbose
        self.proto = load_protocols(a.protocols)
        if "wl_display" not in self.proto:
            sys.exit("wl-keeper: wayland.xml not found (use -p)")
        self.sel = selectors.DefaultSelector()
        self.sessions, self.nsess = [], 0
        self.held = False                       # control "hold": no input reaches the apps
        self.overlay = None                     # control "hold LABEL": the overlay's label while held
        self.inputs = 0                         # input events delivered (status "inputs=N")
        self.lsock = self._listen(a.listen)
        self.sel.register(self.lsock, selectors.EVENT_READ, ("listen", None))
        if a.control:
            self.csock = self._listen(a.control)
            self.sel.register(self.csock, selectors.EVENT_READ, ("control", None))
        log(f"listening on {a.listen}; upstreams {self.upstreams}; {len(self.proto)} interfaces known")

    @staticmethod
    def _listen(path):
        if os.path.exists(path):
            os.unlink(path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.listen(16)
        return s

    def accept(self):
        c, _ = self.lsock.accept()
        self.nsess += 1
        s = Session(self, c, self.nsess)
        s.pid = struct.unpack("3i", c.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
        try:
            s.connect(self.cur)
        except Exception as e:  # noqa: BLE001 - one app's failure must not take the keeper down
            log(f"session {s.n}: upstream {self.cur} unavailable: {e!r}")
            s.close_up()
            c.close()
            return
        self.sessions.append(s)
        self.sel.register(c, selectors.EVENT_READ, ("app", s))
        log(f"session {s.n}: pid {s.pid} connected -> upstream {self.cur} ({len(s.vglobals)} globals offered)")

    def drop(self, s, why):
        log(f"session {s.n}: closed ({why}); {s.stats}")
        s.close()
        if s in self.sessions:
            self.sessions.remove(s)

    def move(self, s, idx):
        try:
            r = s.handoff(idx)
            if self.overlay is not None:
                s.overlay_sync()
            return r
        except Exception as e:  # noqa: BLE001 - a broken session must not take the others down
            log(f"session {s.n}: hand-off to {idx} failed: {e!r} at {where(e)}")
            s.close_up()
            s.lost_at = time.time()
            return None

    def control(self):
        c, _ = self.csock.accept()
        c.settimeout(2)
        try:
            cmd = c.recv(256).decode().strip()
        except OSError:
            c.close()
            return
        if cmd.startswith("to ") or cmd == "next":
            idx = (self.cur + 1) % len(self.upstreams) if cmd == "next" else int(cmd[3:])
            if not 0 <= idx < len(self.upstreams):
                reply = f"error: no upstream {idx}"
            else:
                t0 = time.time()
                self.cur = idx
                todo = [s for s in self.sessions if s.upidx != idx or not s.up_ok]
                ok = sum(1 for s in todo if self.move(s, idx) is not None)
                reply = (f"ok target={idx} moved={ok}/{len(todo)} sessions={len(self.sessions)} "
                         f"in {(time.time() - t0) * 1000:.1f} ms")
        elif cmd == "status":
            lines = [f"target={self.cur} {self.upstreams[self.cur]} inputs={self.inputs}" + (" input=held" if self.held else "")
                     + (f" overlay overlays={sum(len(s.overlays) for s in self.sessions)}" if self.overlay is not None else "")]
            for s in self.sessions:
                live = sum(1 for o in s.objs.values() if not o.dead and not o.zombie)
                lines.append(f"session={s.n} pid={s.pid} upstream={s.upidx} "
                             f"attached={int(s.up_ok)} objects={live} {s.stats}")
            reply = "\n".join(lines)
        elif cmd == "census":
            reply = json.dumps([s.census() for s in self.sessions], indent=1)
        elif cmd in ("hold", "release") or cmd.startswith("hold "):
            hold = cmd != "release"
            if hold != self.held:
                self.held = hold
                for s in self.sessions:
                    if s.up_ok:
                        s.hold_input() if self.held else s.release_input()
            label = (cmd[5:].strip() or self.overlay) if hold else None   # a plain hold keeps the overlay
            if label != self.overlay:
                self.overlay = label
                for s in self.sessions:
                    s.overlay_sync()
            reply = (f"ok input {'held' if self.held else 'released'}" + (" overlay" if self.overlay else "")
                     + f" sessions={len(self.sessions)} overlays={sum(len(s.overlays) for s in self.sessions)}")
            log(f"input {'held' if self.held else 'released'}" + (f", overlay: {self.overlay}" if self.overlay else ""))
        else:
            reply = "error: to N | next | status | census | hold [LABEL] | release"
        try:
            c.sendall((reply + "\n").encode())
        except OSError:
            pass
        c.close()

    def reattach_lost(self):
        now = time.time()
        for s in self.sessions:
            wait = min(REATTACH_EVERY * 2 ** s.fails, 10.0)
            if not s.up_ok and s.lost_at is not None and now - s.lost_at >= wait:
                if self.move(s, self.cur) is None:
                    s.lost_at = now

    def run(self):
        while True:
            waiting = any(not s.up_ok for s in self.sessions)
            for key, _ in self.sel.select(REATTACH_EVERY if waiting else None):
                kind, s = key.data
                if kind == "listen":
                    self.accept()
                elif kind == "control":
                    self.control()
                elif kind == "app":
                    if s not in self.sessions:
                        continue
                    try:
                        ok = s.read_app()
                    except Exception as e:  # noqa: BLE001
                        log(f"session {s.n}: error handling an app request: {e!r} at {where(e)}")
                        ok = False
                    if not ok:
                        self.drop(s, "app disconnected")
                elif kind == "up":
                    if s not in self.sessions or key.fileobj is not s.upsock or not s.up_ok:
                        continue
                    try:
                        ok = s.read_up()
                    except Exception as e:  # noqa: BLE001
                        log(f"session {s.n}: error handling an upstream event: {e!r} at {where(e)}")
                        ok = False
                    if not ok:
                        s.upstream_lost("closed")
            self.reattach_lost()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--control")
    ap.add_argument("-p", "--protocols", action="append")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("listen")
    ap.add_argument("upstreams", nargs="+")
    a = ap.parse_args()
    a.protocols = a.protocols or [p for p in DEFAULT_PROTOCOLS if os.path.exists(p)]
    k = Keeper(a)

    def terminate(signum, _frame):
        # KWin attributes the app's windows to the keeper (it is the client KWin sees), so KWin's
        # "terminate" on a hung window lands here: pass it on to the apps, then go.
        for s in k.sessions:
            if s.pid:
                try:
                    os.kill(s.pid, signal.SIGTERM)
                except OSError:
                    pass
        log(f"signal {signum}: SIGTERM passed on to {[s.pid for s in k.sessions]}")
        sys.exit(0)

    signal.signal(signal.SIGTERM, terminate)
    k.run()


if __name__ == "__main__":
    main()
