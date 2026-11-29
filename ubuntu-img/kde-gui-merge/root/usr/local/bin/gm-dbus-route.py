#!/usr/bin/env python3
"""gm-dbus-route: an app's session-bus connection, with chosen services on the owner's desktop.

  gm-dbus-route --listen SOCKET --bus ADDRESS --peer-bus ADDRESS --flag FILE [--route NAME]...
  gm-dbus-route --relay --listen SOCKET --bus ADDRESS
  gm-dbus-route --no-route --listen SOCKET --bus ADDRESS

The shared app is started with DBUS_SESSION_BUS_ADDRESS=unix:path=SOCKET. It
keeps one bus connection, to its home bus (--bus, the desktop it runs on),
for its whole life. While FILE exists (gm-lockd's hook creates it while the
human holds the app), method calls addressed to a routed name (--route;
default: notifications and portals) go to the human's bus (--peer-bus)
instead. Their replies, and the signals the app subscribed to from those
services, come back on the app's connection. So:
  - a notification the app sends pops up on the human's desktop, and the
    app gets its id and its ActionInvoked / NotificationClosed signals;
  - a portal dialog (file chooser...) opens on the human's desktop. Its
    parent window handle is valid there, because wl-keeper has re-created the
    app's windows on that compositor. Its Response signal comes back to the
    app.
Everything else (the app's own names, settings, a11y registration, KWin...)
stays on the home bus.

How (per app connection):
  - SASL with the home bus is passed through; after BEGIN both directions
    are framed into whole messages.
  - A routed call is re-sent on the router's own connection to the peer bus,
    with a serial of that connection. The reply comes back with the app's
    serial, the app's unique name as destination, and as sender the home
    bus's owner of the routed name (GLib and Qt match signals and replies to
    the owner they track on the bus they're connected to).
  - Match rules the app adds with sender='<routed name>' are also added on
    the peer bus. Matching signals from there are forwarded the same way.
  - Paths are not rewritten. A portal's request path contains the caller's
    unique name, which differs on the peer bus. GTK and Qt use the handle
    the call returns, and re-subscribe if it differs from what they expected.

Tray icons (StatusNotifierItem) work the other way round: the app registers
once, then the desktop's tray calls into the app. While FILE exists, the
router claims the app's item name on the peer bus and registers it with the
peer's StatusNotifierWatcher. The tray's calls (properties, Activate, menu)
are forwarded to the app, the app's replies go back, and the app's signals
are copied to the peer bus. When FILE goes, the router drops its peer
connection, so the item disappears there. Other calls from peer services
into the app get an error.

The home bus connection survives a move. If it dies (the app, its keeper
and its router were moved to another desktop with CRIU, or the bus
restarted), the router reconnects to the home bus address (which on the new
desktop is that desktop's bus) and, for the app:
  - re-requests its well-known names, replays its match rules and its tray
    registrations;
  - answers its calls still waiting for a reply with an error
    (org.freedesktop.DBus.Error.Disconnected);
  - keeps its unique name: the bus gives a new one, and messages to it are
    delivered to the app under the old.
So an app with no reconnect code (GTK, Chromium...) keeps working on D-Bus
after the move. QtDBus and GDBus would otherwise just lose the connection.

--relay: a plain pass-through, run on the human's desktop with --listen in
its runtime dir (which the app's desktop sees). --peer-bus points at it.
The services there then see a caller in their own pid namespace:
xdg-desktop-portal refuses a caller whose pid it can't look up ("Could not
determine PID"), and the router itself runs in the app's container.

Put the app's SOCKET at a /tmp/dbus-* path: Ubuntu's AppArmor profiles for
confined clients (notify-send...) only allow session-bus sockets there and
at /run/user/UID/bus.
"""
import argparse
import collections
import itertools
import os
import re
import socket
import struct
import sys
import threading
import time

METHOD_CALL, METHOD_RETURN, ERROR, SIGNAL = 1, 2, 3, 4
NO_REPLY_EXPECTED = 0x1
F_PATH, F_INTERFACE, F_MEMBER, F_ERROR, F_REPLY_SERIAL, F_DEST, F_SENDER, F_SIG, F_FDS = range(1, 10)
FIELD_SIG = {F_PATH: "o", F_INTERFACE: "s", F_MEMBER: "s", F_ERROR: "s", F_REPLY_SERIAL: "u",
             F_DEST: "s", F_SENDER: "s", F_SIG: "g", F_FDS: "u"}
DEFAULT_ROUTES = ["org.freedesktop.Notifications", "org.freedesktop.portal.Desktop"]
# A call to the home owner's unique name (GDBusProxy sends there) is routed when its interface
# or object path belongs to the routed service; the owner may hold other names too (plasmashell).
SERVICE_SCOPE = {
    "org.freedesktop.Notifications": ("org.freedesktop.Notifications", "/org/freedesktop/Notifications"),
    "org.freedesktop.portal.Desktop": ("org.freedesktop.portal.", "/org/freedesktop/portal/desktop"),
}
BUS = ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")


def log(msg):
    print(f"[gm-dbus-route {time.time():.3f}] {msg}", flush=True)


def sockaddr(address):
    """unix:path=... or unix:abstract=... (first transport) -> AF_UNIX address."""
    for transport in address.split(";"):
        if not transport.startswith("unix:"):
            continue
        kv = dict(p.split("=", 1) for p in transport[5:].split(",") if "=" in p)
        if "path" in kv:
            return kv["path"]
        if "abstract" in kv:
            return "\0" + kv["abstract"]
    raise SystemExit(f"unsupported bus address {address!r}")


# ---------------------------------------------------------------- messages
class Msg:
    """One D-Bus message: header fields decoded, body kept as bytes."""

    def __init__(self, raw):
        self.e = "<" if raw[0:1] == b"l" else ">"
        self.endian, self.type, self.flags = raw[0:1], raw[1], raw[2]
        blen, self.serial, flen = struct.unpack_from(self.e + "III", raw, 4)
        pos, end, self.f = 16, 16 + flen, {}
        while pos < end:
            pos = (pos + 7) & ~7
            code, siglen = raw[pos], raw[pos + 1]
            sig = raw[pos + 2:pos + 2 + siglen].decode()
            pos += 3 + siglen
            if sig in ("s", "o"):
                pos = (pos + 3) & ~3
                n = struct.unpack_from(self.e + "I", raw, pos)[0]
                self.f[code] = raw[pos + 4:pos + 4 + n].decode(errors="replace")
                pos += 5 + n
            elif sig == "g":
                n = raw[pos]
                self.f[code] = raw[pos + 1:pos + 1 + n].decode()
                pos += 2 + n
            elif sig == "u":
                pos = (pos + 3) & ~3
                self.f[code] = struct.unpack_from(self.e + "I", raw, pos)[0]
                pos += 4
            else:
                raise ValueError(f"header field {code} has signature {sig!r}")
        self.body = raw[len(raw) - blen:] if blen else b""

    def first_string(self):
        """The body's first argument, if the signature starts with s/o."""
        if not self.body or self.f.get(F_SIG, "")[:1] not in ("s", "o"):
            return None
        n = struct.unpack_from(self.e + "I", self.body, 0)[0]
        return self.body[4:4 + n].decode(errors="replace")

    def encode(self):
        e = self.e
        h = bytearray(self.endian + bytes([self.type, self.flags, 1])) + bytearray(12)

        def pad(n):
            h.extend(b"\0" * (-len(h) % n))

        for code in sorted(self.f):
            sig, v = FIELD_SIG[code], self.f[code]
            pad(8)
            h.extend(bytes([code, 1]) + sig.encode() + b"\0")
            if sig == "u":
                pad(4)
                h.extend(struct.pack(e + "I", v))
            elif sig == "g":
                h.extend(bytes([len(v)]) + v.encode() + b"\0")
            else:
                pad(4)
                b = v.encode()
                h.extend(struct.pack(e + "I", len(b)) + b + b"\0")
        flen = len(h) - 16
        pad(8)
        struct.pack_into(e + "III", h, 4, len(self.body), self.serial, flen)
        return bytes(h) + self.body


def new_msg(mtype, serial, fields, sig="", body=b"", flags=0):
    m = Msg.__new__(Msg)
    m.e, m.endian, m.type, m.flags, m.serial = "<", b"l", mtype, flags, serial
    m.f = dict(fields)
    if sig:
        m.f[F_SIG] = sig
    m.body = body
    return m


def su_body(s, u):
    b = string_body(s)
    return b + b"\0" * (-len(b) % 4) + struct.pack("<I", u)


def so_body(s, o):
    """A (so) body (AT-SPI's Embed): a string and an object path."""
    b = bytearray(string_body(s))
    b.extend(b"\0" * (-len(b) % 4))
    raw = o.encode()
    return bytes(b) + struct.pack("<I", len(raw)) + raw + b"\0"


def so_args(m):
    """The (string, object path) at the start of a message's body."""
    e, b = m.e, m.body
    n = struct.unpack_from(e + "I", b, 0)[0]
    s = b[4:4 + n].decode()
    off = (4 + n + 1 + 3) & ~3
    k = struct.unpack_from(e + "I", b, off)[0]
    return s, b[off + 4:off + 4 + k].decode()


# ---- message bodies, for rewriting a bus name inside them (AT-SPI object references carry the
# app's own unique name, which changes when the router re-makes its connection)
ALIGN = {"y": 1, "b": 4, "n": 2, "q": 2, "i": 4, "u": 4, "x": 8, "t": 8, "d": 8, "h": 4,
         "s": 4, "o": 4, "g": 1, "a": 4, "(": 8, "{": 8, "v": 1}
FMT = {"y": "B", "b": "I", "n": "h", "q": "H", "i": "i", "u": "I", "x": "q", "t": "Q", "d": "d", "h": "I"}


def one_type(sig, i=0):
    """End index of the complete type starting at sig[i]."""
    c = sig[i]
    if c == "a":
        return one_type(sig, i + 1)
    if c in "({":
        close, depth, j = {"(": ")", "{": "}"}[c], 0, i
        while True:
            if sig[j] in "({":
                depth += 1
            elif sig[j] in ")}":
                depth -= 1
                if depth == 0:
                    return j + 1
            j += 1
    return i + 1


def types_of(sig):
    out, i = [], 0
    while i < len(sig):
        j = one_type(sig, i)
        out.append(sig[i:j])
        i = j
    return out


def _pad(off, t):
    a = ALIGN[t[0]]
    return (off + a - 1) & ~(a - 1)


def unmarshal(e, buf, off, t):
    c = t[0]
    off = _pad(off, t)
    if c in FMT:
        v = struct.unpack_from(e + FMT[c], buf, off)[0]
        return v, off + struct.calcsize(FMT[c])
    if c in "so":
        n = struct.unpack_from(e + "I", buf, off)[0]
        return bytes(buf[off + 4:off + 4 + n]).decode(errors="surrogateescape"), off + 5 + n
    if c == "g":
        n = buf[off]
        return bytes(buf[off + 1:off + 1 + n]).decode(), off + 2 + n
    if c == "v":
        sig, off = unmarshal(e, buf, off, "g")
        v, off = unmarshal(e, buf, off, sig)
        return (sig, v), off
    if c == "a":
        n = struct.unpack_from(e + "I", buf, off)[0]
        start = _pad(off + 4, t[1:])
        items, off = [], start
        while off < start + n:
            v, off = unmarshal(e, buf, off, t[1:])
            items.append(v)
        return items, start + n
    vals = []                                   # ( or {
    for tt in types_of(t[1:-1]):
        v, off = unmarshal(e, buf, off, tt)
        vals.append(v)
    return vals, off


def marshal(e, out, t, v):
    c = t[0]
    out.extend(b"\0" * (_pad(len(out), t) - len(out)))
    if c in FMT:
        out.extend(struct.pack(e + FMT[c], v))
    elif c in "so":
        raw = v.encode(errors="surrogateescape")
        out.extend(struct.pack(e + "I", len(raw)) + raw + b"\0")
    elif c == "g":
        out.extend(bytes([len(v)]) + v.encode() + b"\0")
    elif c == "v":
        marshal(e, out, "g", v[0])
        marshal(e, out, v[0], v[1])
    elif c == "a":
        at = len(out)
        out.extend(b"\0\0\0\0")
        out.extend(b"\0" * (_pad(len(out), t[1:]) - len(out)))
        start = len(out)
        for item in v:
            marshal(e, out, t[1:], item)
        struct.pack_into(e + "I", out, at, len(out) - start)
    else:
        for tt, item in zip(types_of(t[1:-1]), v):
            marshal(e, out, tt, item)


def replace_strings(t, v, old, new):
    c = t[0]
    if c == "s":
        return new if v == old else v
    if c == "v":
        return (v[0], replace_strings(v[0], v[1], old, new))
    if c == "a":
        return [replace_strings(t[1:], x, old, new) for x in v]
    if c in "({":
        return [replace_strings(tt, x, old, new) for tt, x in zip(types_of(t[1:-1]), v)]
    return v


def rename_in_body(m, old, new):
    """Replace the string `old` (a bus name) by `new` wherever it is an argument in m's body."""
    sig = m.f.get(F_SIG, "")
    vals, off = [], 0
    for t in types_of(sig):
        v, off = unmarshal(m.e, m.body, off, t)
        vals.append(replace_strings(t, v, old, new))
    out = bytearray()
    for t, v in zip(types_of(sig), vals):
        marshal(m.e, out, t, v)
    m.body = bytes(out)


def string_body(*strings):
    b = bytearray()
    for s in strings:
        b.extend(b"\0" * (-len(b) % 4))
        raw = s.encode()
        b.extend(struct.pack("<I", len(raw)) + raw + b"\0")
    return bytes(b)


def message_len(buf):
    """Length of the first complete message in buf, or 0 if incomplete."""
    if len(buf) < 16:
        return 0
    e = "<" if buf[0:1] == b"l" else ">"
    body_len = struct.unpack_from(e + "I", buf, 4)[0]
    flen = struct.unpack_from(e + "I", buf, 12)[0]
    total = ((16 + flen + 7) & ~7) + body_len
    return total if len(buf) >= total else 0


def recv(sock, fdq):
    data, fds, _, _ = socket.recv_fds(sock, 65536, 64)
    fdq.extend(fds)
    return data


def send(sock, raw, fds=()):
    try:
        if fds:
            socket.send_fds(sock, [raw], list(fds))
        else:
            sock.sendall(raw)
    finally:
        for fd in fds:
            os.close(fd)


def take_fds(fdq, m):
    return [fdq.popleft() for _ in range(min(m.f.get(F_FDS, 0), len(fdq)))]


def match_sender(rule):
    m = re.search(r"sender='([^']*)'", rule)
    return m.group(1) if m else None


# ---------------------------------------------------------------- a plain client connection
class BusClient:
    """The router's own connection to a bus: EXTERNAL auth, Hello, synchronous calls, and a
    reader thread that hands every other message to `on_message`."""

    def __init__(self, address, on_message=None):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(sockaddr(address))
        self.sock.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        self._line(b"OK")
        self.sock.sendall(b"NEGOTIATE_UNIX_FD\r\n")
        self._line(b"AGREE_UNIX_FD")
        self.sock.sendall(b"BEGIN\r\n")
        self.serials = itertools.count(1)
        self.wlock = threading.Lock()
        self.waiting = {}                       # serial -> [Event, reply Msg]
        self.on_message = on_message
        self.buf, self.fdq = b"", collections.deque()
        threading.Thread(target=self._reader, daemon=True).start()
        self.name = self.call(*BUS, "Hello").first_string()

    def _line(self, want):
        buf = b""
        while not buf.endswith(b"\r\n"):
            d = self.sock.recv(1)
            if not d:
                raise OSError("bus closed during auth")
            buf += d
        if not buf.startswith(want):
            raise OSError(f"bus auth: {buf!r}")

    def send(self, m, fds=()):
        with self.wlock:
            m.serial = next(self.serials)
            send(self.sock, m.encode(), fds)
        return m.serial

    def call(self, dest, path, iface, member, *strings, timeout=5, sig=None, body=None):
        m = new_msg(METHOD_CALL, 0, {F_DEST: dest, F_PATH: path, F_INTERFACE: iface, F_MEMBER: member},
                    sig if sig is not None else "s" * len(strings),
                    body if body is not None else string_body(*strings))
        w = [threading.Event(), None]
        with self.wlock:
            m.serial = next(self.serials)
            self.waiting[m.serial] = w
            send(self.sock, m.encode())
        if not w[0].wait(timeout):
            self.waiting.pop(m.serial, None)
            raise TimeoutError(f"{member}: no reply")
        if w[1].type == ERROR:
            raise RuntimeError(f"{member}: {w[1].f.get(F_ERROR)} {w[1].first_string()}")
        return w[1]

    def _reader(self):
        try:
            while True:
                d = recv(self.sock, self.fdq)
                if not d:
                    break
                self.buf += d
                n = message_len(self.buf)
                while n:
                    raw, self.buf = self.buf[:n], self.buf[n:]
                    m = Msg(raw)
                    fds = take_fds(self.fdq, m)
                    w = self.waiting.pop(m.f.get(F_REPLY_SERIAL), None) if m.type in (METHOD_RETURN, ERROR) else None
                    if w is not None:
                        for fd in fds:
                            os.close(fd)
                        w[1] = m
                        w[0].set()
                    elif self.on_message is not None:
                        self.on_message(m, fds)
                    else:
                        for fd in fds:
                            os.close(fd)
                    n = message_len(self.buf)
        except OSError:
            pass
        log(f"bus connection {self.name} closed")

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


# ---------------------------------------------------------------- the router
class Router:
    def __init__(self, a):
        self.home, self.peer_address, self.flag, self.routes = a.bus, a.peer_bus, a.flag, set(a.route)
        self.home_owner = {}                    # routed name -> its owner's unique name on the home bus
        if self.routes:
            threading.Thread(target=self.watch_home_owners, daemon=True).start()

    def routed(self):
        return os.path.exists(self.flag)

    def route_name(self, m):
        """The routed name a method call is for, or None."""
        dest = m.f.get(F_DEST)
        if dest in self.routes:
            return dest
        if not dest or not dest.startswith(":"):
            return None
        for name, owner in list(self.home_owner.items()):
            if owner == dest:
                iface, path = SERVICE_SCOPE.get(name, (name, "/" + name.replace(".", "/")))
                if m.f.get(F_INTERFACE, "").startswith(iface) or m.f.get(F_PATH, "").startswith(path):
                    return name
        return None

    def watch_home_owners(self):
        conn, started = None, {}
        while True:
            try:
                if conn is None:
                    conn = BusClient(self.home)
                for n in self.routes:
                    try:
                        self.home_owner[n] = conn.call(*BUS, "GetNameOwner", n).first_string()
                    except RuntimeError:
                        # not running at home: start it, so the app's bus library has an owner to
                        # match the routed signals against (GLib >= 2.80.1 and Qt drop others)
                        self.home_owner.pop(n, None)
                        if time.time() - started.get(n, 0) > 30:
                            started[n] = time.time()
                            try:
                                conn.call(*BUS, "StartServiceByName", sig="su", body=su_body(n, 0), timeout=10)
                            except (RuntimeError, TimeoutError) as e:
                                log(f"cannot start {n} on the home bus: {e}")
            except Exception as e:  # noqa: BLE001
                log(f"home owner watch: {e!r}")
                if conn is not None:
                    conn.close()
                conn = None
            time.sleep(1)

    def serve(self, listen):
        if os.path.exists(listen):
            os.unlink(listen)
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(listen)
        srv.listen(64)
        if self.routes:
            log(f"listening on {listen} -> {self.home}; routing {sorted(self.routes)} to {self.peer_address} "
                f"while {self.flag} exists")
        else:
            log(f"relay: listening on {listen} -> {self.home}")
        while True:
            c, _ = srv.accept()
            threading.Thread(target=Connection(self, c).run, daemon=True).start()


class Connection:
    """One app connection: the home bus passed through, routed calls to the peer bus."""

    def __init__(self, router, client):
        self.r, self.client = router, client
        self.name = None                        # the app's unique name on the home bus
        self.wlock = threading.Lock()
        self.rules = set()                      # the app's match rules about routed names
        self.peer = None                        # BusClient to the peer bus, made on first use
        self.pending = {}                       # peer serial -> (app serial, routed name)
        self.peer_owner = {}                    # unique name on the peer bus -> routed name
        self.out_serials = itertools.count(0x7FFF0000)
        self.owned = set()                      # well-known names the app asked for
        self.sni = []                           # services the app registered as tray items
        self.incoming = {}                      # serial given to the app -> (peer serial, peer caller)
        self.on_peer = False                    # its tray items are registered on the peer bus
        self.all_rules = []                     # every match rule the app added (replayed on reconnect)
        self.calls = {}                         # the app's calls to the home bus awaiting a reply
        self.home_name = None                   # its unique name on the current home connection
        self.slock = threading.Lock()           # writes to the home bus
        self.block = threading.Lock()           # reconnecting
        self.internal = set()                   # the router's own call serials on the home connection
        self.own_serials = itertools.count(0x7FFE0000)
        self.leftover = b""                     # bytes read past the Hello reply on a new connection
        self.embeds = []                        # AT-SPI registrations (Embed): (dest, path, plug path)

    def run(self):
        self.bus = socket.socket(socket.AF_UNIX)
        try:
            self.bus.connect(sockaddr(self.r.home))
        except OSError as e:
            log(f"cannot reach the home bus: {e}")
            self.client.close()
            return
        self.begun = threading.Event()
        self.alive = True
        threading.Thread(target=self.home_to_app, daemon=True).start()
        threading.Thread(target=self.watch_flag, daemon=True).start()
        try:
            self.app_to_home()
        finally:
            for s in (self.client, self.bus):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.alive = False
            if self.peer is not None:
                self.peer.close()

    def to_app(self, raw, fds=()):
        with self.wlock:
            send(self.client, raw, fds)

    # ---- app -> home bus, or the peer bus
    def app_to_home(self):
        buf, fdq = b"", collections.deque()
        try:
            while not self.begun.is_set():          # SASL: whole lines until BEGIN
                data = recv(self.client, fdq)
                if not data:
                    return
                buf += data
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    self.bus.sendall(line + b"\r\n")
                    if line.lstrip(b"\0") == b"BEGIN":
                        self.begun.set()
                        break
            while True:
                n = message_len(buf)
                while n:
                    raw, buf = buf[:n], buf[n:]
                    m = Msg(raw)
                    fds = take_fds(fdq, m)
                    dest = m.f.get(F_DEST)
                    if m.type in (METHOD_RETURN, ERROR) and m.f.get(F_REPLY_SERIAL) in self.incoming:
                        self.reply_to_peer(m, fds)       # the app answering the peer's tray
                        n = message_len(buf)
                        continue
                    self.watch_app(m)
                    if m.type == SIGNAL and F_DEST not in m.f and self.on_peer and self.peer is not None:
                        copy = Msg(raw)                  # the tray there listens for its signals
                        copy.f.pop(F_SENDER, None)
                        self.peer.send(copy)
                    name = self.r.route_name(m) if m.type == METHOD_CALL else None
                    if name and self.r.routed() and self.to_peer(m, fds, name):
                        pass
                    else:
                        if m.type == METHOD_CALL and dest == BUS[0] and m.f.get(F_MEMBER) in ("AddMatch", "RemoveMatch"):
                            self.mirror_rule(m)
                        if self.home_name != self.name and self.name and self.name.encode() in m.body:
                            try:                         # its old unique name, inside the body (AT-SPI)
                                rename_in_body(m, self.name, self.home_name)
                                raw = m.encode()
                            except (struct.error, IndexError, ValueError, KeyError) as e:
                                log(f"{self.name}: body rewrite failed ({m.f.get(F_SIG)}): {e!r}")
                        self.home_send(m, raw, fds)
                    n = message_len(buf)
                data = recv(self.client, fdq)
                if not data:
                    return
                buf += data
        except OSError:
            pass

    # ---- the home connection, and getting it back
    def home_send(self, m, raw, fds):
        if m.type == METHOD_CALL and not m.flags & NO_REPLY_EXPECTED:
            self.calls[m.serial] = time.time()
        for _ in range(2):
            bus = self.bus
            try:
                with self.slock:
                    send(bus, raw, fds)
                return
            except OSError:
                fds = ()                         # closed by send(); a resend goes without them
                if not self.reconnect(bus):
                    break
        log(f"{self.name}: home bus unreachable; {m.f.get(F_MEMBER)} dropped")

    def reconnect(self, dead):
        """Replace the dead home connection with a new one to the same address. True if done."""
        with self.block:
            if self.bus is not dead:
                return True                      # the other thread did it
            for attempt in range(30):
                try:
                    s, name, rest = self.open_home()
                    break
                except (OSError, ValueError) as e:
                    if attempt == 0:
                        log(f"{self.name}: home bus lost; reconnecting ({e!r})")
                    time.sleep(1)
            else:
                log(f"{self.name}: home bus did not come back")
                return False
            old_name, self.home_name, self.leftover, self.bus = self.home_name, name, rest, s
            for serial in list(self.calls):      # these replies will never come
                self.calls.pop(serial, None)
                err = new_msg(ERROR, next(self.out_serials),
                              {F_REPLY_SERIAL: serial, F_DEST: self.name or "",
                               F_ERROR: "org.freedesktop.DBus.Error.Disconnected"},
                              "s", string_body("gui-merge: the bus connection was re-made"))
                self.to_app(err.encode())
            redo = ([("RequestName", "su", su_body(n, 4)) for n in sorted(self.owned)] +
                    [("AddMatch", "s", string_body(r)) for r in self.all_rules])
            for member, sig, body in redo:
                self.own_call(BUS, member, sig, body)
            for svc in self.sni:
                self.own_call(("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                               "org.kde.StatusNotifierWatcher"), "RegisterStatusNotifierItem", "s", string_body(svc))
            for dest, path, plug in self.embeds:  # AT-SPI: the app's root, under its new unique name
                self.own_call((dest, path, "org.a11y.atspi.Socket"), "Embed", "(so)", so_body(name, plug))
            log(f"{self.name}: home bus re-made as {name} (was {old_name}): {len(self.owned)} names, "
                f"{len(self.all_rules)} match rules, {len(self.sni)} tray items, "
                f"{len(self.embeds)} AT-SPI registrations replayed")
            return True

    def open_home(self):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(5)
        s.connect(sockaddr(self.r.home))
        s.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        buf = b""
        for want in (b"OK", b"AGREE_UNIX_FD"):
            while b"\r\n" not in buf:
                d = s.recv(4096)
                if not d:
                    raise OSError("closed during auth")
                buf += d
            line, buf = buf.split(b"\r\n", 1)
            if not line.startswith(want):
                raise OSError(f"auth: {line!r}")
            if want == b"OK":
                s.sendall(b"NEGOTIATE_UNIX_FD\r\n")
        s.sendall(b"BEGIN\r\n")
        hello = new_msg(METHOD_CALL, next(self.own_serials),
                        {F_DEST: BUS[0], F_PATH: BUS[1], F_INTERFACE: BUS[2], F_MEMBER: "Hello"})
        s.sendall(hello.encode())
        while not message_len(buf):
            d = s.recv(65536)
            if not d:
                raise OSError("closed before Hello")
            buf += d
        n = message_len(buf)
        reply, rest = Msg(buf[:n]), buf[n:]
        if reply.f.get(F_REPLY_SERIAL) != hello.serial or reply.type != METHOD_RETURN:
            raise ValueError("no Hello reply")
        s.settimeout(None)
        return s, reply.first_string(), rest

    def own_call(self, where, member, sig, body):
        m = new_msg(METHOD_CALL, next(self.own_serials),
                    {F_DEST: where[0], F_PATH: where[1], F_INTERFACE: where[2], F_MEMBER: member}, sig, body)
        self.internal.add(m.serial)
        with self.slock:
            send(self.bus, m.encode())

    # ---- tray items (StatusNotifierItem): the peer's tray calls into the app
    def watch_app(self, m):
        if m.type != METHOD_CALL:
            return
        member = m.f.get(F_MEMBER)
        if m.f.get(F_DEST) == BUS[0] and member in ("AddMatch", "RemoveMatch"):
            rule = m.first_string()
            if member == "AddMatch":
                self.all_rules.append(rule)
            elif rule in self.all_rules:
                self.all_rules.remove(rule)
        if m.f.get(F_DEST) == BUS[0] and member == "ReleaseName":
            self.owned.discard(m.first_string())
        if m.f.get(F_DEST) == BUS[0] and member == "RequestName":
            self.owned.add(m.first_string())
        if member == "Embed" and m.f.get(F_INTERFACE) == "org.a11y.atspi.Socket":
            try:
                self.embeds.append((m.f.get(F_DEST), m.f.get(F_PATH), so_args(m)[1]))
            except (struct.error, UnicodeDecodeError):
                pass
        elif member == "RegisterStatusNotifierItem" and m.f.get(F_INTERFACE) == "org.kde.StatusNotifierWatcher":
            self.sni.append(m.first_string())
            log(f"{self.name}: tray item {self.sni[-1]}")
            if self.on_peer:
                threading.Thread(target=self.tray_follow, args=(True,), daemon=True).start()

    def watch_flag(self):
        state = None
        while self.alive:
            routed = self.r.routed()
            if routed != state and (self.sni or not routed):
                state = routed
                self.tray_follow(routed)
            time.sleep(0.5)

    def tray_follow(self, routed):
        try:
            if routed and self.sni:
                peer = self.ensure_peer()
                for name in sorted(self.owned):
                    if any(name == svc or svc.startswith(name + "/") for svc in self.sni):
                        peer.call(*BUS, "RequestName", sig="su", body=su_body(name, 4))     # DO_NOT_QUEUE
                for svc in self.sni:
                    peer.call("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                              "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem", svc)
                self.on_peer = True
                log(f"{self.name}: tray items {self.sni} registered on the peer bus as {peer.name}")
            elif not routed and self.on_peer:
                self.on_peer = False
                if self.peer is not None:
                    self.peer.close()                # its names go, and the peer's tray drops the items
                self.peer = None
                log(f"{self.name}: tray items gone from the peer bus")
        except (OSError, TimeoutError, RuntimeError) as e:
            log(f"{self.name}: tray items on the peer bus: {e!r}")

    def call_from_peer(self, m, fds):
        """The peer's tray calling the app's item: deliver it as a call to the app."""
        out = next(self.out_serials)
        if not m.flags & NO_REPLY_EXPECTED:
            self.incoming[out] = (m.serial, m.f.get(F_SENDER))
        m.serial = out
        if self.name:
            m.f[F_DEST] = self.name
        self.to_app(m.encode(), fds)

    def reply_to_peer(self, m, fds):
        pserial, caller = self.incoming.pop(m.f[F_REPLY_SERIAL])
        m.f[F_REPLY_SERIAL] = pserial
        m.f.pop(F_SENDER, None)
        if caller:
            m.f[F_DEST] = caller
        if self.peer is not None:
            self.peer.send(m, fds)
        else:
            for fd in fds:
                os.close(fd)

    def ensure_peer(self):
        if self.peer is None:
            self.peer = BusClient(self.r.peer_address, self.from_peer)
            log(f"{self.name}: peer connection {self.peer.name}")
            for rule in self.rules:
                self.peer_rule("AddMatch", rule)
        return self.peer

    def to_peer(self, m, fds, name):
        """Route one call for `name` to the peer bus. False (send it home instead) if the peer
        is unreachable."""
        try:
            peer = self.ensure_peer()
            # who answers for this name there, to map its signals back to the name
            try:
                self.peer_owner[peer.call(*BUS, "GetNameOwner", name).first_string()] = name
            except RuntimeError:                     # activatable: the call below starts it
                threading.Thread(target=self.resolve_peer_owner, args=(name,), daemon=True).start()
            app_serial = m.serial
            m.f.pop(F_SENDER, None)
            m.f[F_DEST] = name                       # the home owner's unique name means nothing there
            if not m.flags & NO_REPLY_EXPECTED:
                with peer.wlock:                     # register before the reply can arrive
                    m.serial = next(peer.serials)
                    self.pending[m.serial] = (app_serial, m.f[F_DEST])
                    send(peer.sock, m.encode(), fds)
            else:
                peer.send(m, fds)
            log(f"ROUTE {self.name} -> peer {m.f[F_DEST]}: {m.f.get(F_INTERFACE, '')}.{m.f.get(F_MEMBER, '')}")
            return True
        except (OSError, TimeoutError, RuntimeError) as e:
            log(f"peer bus unreachable ({e!r}); {m.f.get(F_MEMBER)} goes home")
            if self.peer is not None:
                self.peer.close()
            self.peer = None
            return False

    def resolve_peer_owner(self, name):
        for _ in range(20):
            time.sleep(0.5)
            try:
                self.peer_owner[self.peer.call(*BUS, "GetNameOwner", name).first_string()] = name
                return
            except (RuntimeError, TimeoutError, AttributeError, OSError):
                pass

    def mirror_rule(self, m):
        rule = m.first_string() or ""
        if match_sender(rule) not in self.r.routes:
            return
        if m.f[F_MEMBER] == "AddMatch":
            self.rules.add(rule)
        else:
            self.rules.discard(rule)
        if self.peer is not None:
            self.peer_rule(m.f[F_MEMBER], rule)

    def peer_rule(self, member, rule):
        self.peer.send(new_msg(METHOD_CALL, 0, {F_DEST: BUS[0], F_PATH: BUS[1], F_INTERFACE: BUS[2],
                                                F_MEMBER: member}, "s", string_body(rule), NO_REPLY_EXPECTED))

    # ---- peer bus -> app
    def from_peer(self, m, fds):
        if m.type in (METHOD_RETURN, ERROR):
            p = self.pending.pop(m.f.get(F_REPLY_SERIAL), None)
            if p is None:
                for fd in fds:
                    os.close(fd)
                return
            app_serial, name = p
            m.f[F_REPLY_SERIAL] = app_serial
            self.deliver(m, fds, name)
        elif m.type == SIGNAL:
            name = self.peer_owner.get(m.f.get(F_SENDER))
            if name is None and m.f.get(F_SENDER) == BUS[0]:
                for fd in fds:
                    os.close(fd)
                return                               # the peer bus's own signals (NameAcquired...)
            self.deliver(m, fds, name)
        elif self.on_peer:                           # the peer's tray calling the app's item
            self.call_from_peer(m, fds)
        else:                                        # a peer service calling back into the app
            for fd in fds:
                os.close(fd)
            log(f"not routed: call from the peer bus {m.f.get(F_SENDER)} "
                f"{m.f.get(F_INTERFACE, '')}.{m.f.get(F_MEMBER, '')}")
            if not m.flags & NO_REPLY_EXPECTED:
                self.peer.send(new_msg(ERROR, 0, {F_REPLY_SERIAL: m.serial, F_DEST: m.f.get(F_SENDER, ""),
                                                  F_ERROR: "org.freedesktop.DBus.Error.UnknownMethod"},
                                       "s", string_body("gui-merge: calls into a routed app are not routed")))

    def deliver(self, m, fds, name):
        """To the app as if from the home bus: its destination, and the home owner of the name."""
        m.serial = next(self.out_serials)
        if self.name and (F_DEST in m.f or m.type != SIGNAL):
            m.f[F_DEST] = self.name
        if name is not None:
            m.f[F_SENDER] = self.r.home_owner.get(name, name)
        self.to_app(m.encode(), fds)

    # ---- home bus -> app
    def home_to_app(self):
        buf, fdq = b"", collections.deque()
        try:
            while True:
                bus = self.bus
                try:
                    data = recv(bus, fdq)
                except OSError:
                    data = b""
                if not data:
                    if not self.alive or not self.begun.is_set() or not self.reconnect(bus):
                        return
                    buf, fdq = self.leftover, collections.deque()
                    self.leftover = b""
                elif not self.begun.is_set():
                    self.to_app(data)                # SASL replies
                    continue
                else:
                    buf += data
                n = message_len(buf)
                while n:
                    raw, buf = buf[:n], buf[n:]
                    m = Msg(raw)
                    fds = take_fds(fdq, m)
                    if self.name is None and m.type == METHOD_RETURN and m.f.get(F_SIG) == "s":
                        self.name = self.home_name = m.first_string()     # the reply to Hello
                    if m.type in (METHOD_RETURN, ERROR):
                        rs = m.f.get(F_REPLY_SERIAL)
                        if rs in self.internal:      # the router's own replayed calls
                            self.internal.discard(rs)
                            for fd in fds:
                                os.close(fd)
                            n = message_len(buf)
                            continue
                        self.calls.pop(rs, None)
                    if self.home_name != self.name and m.f.get(F_DEST) == self.home_name:
                        m.f[F_DEST] = self.name     # the app keeps the unique name it was given
                        raw = m.encode()
                    self.to_app(raw, fds)
                    n = message_len(buf)
        except OSError:
            pass
        finally:
            for s in (self.client, self.bus):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", required=True)
    ap.add_argument("--bus", required=True, help="the app's home bus address")
    ap.add_argument("--peer-bus", help="the human's bus address (their --relay socket)")
    ap.add_argument("--flag", help="routed while this file exists")
    ap.add_argument("--route", action="append", help=f"a well-known name to route (default {DEFAULT_ROUTES})")
    ap.add_argument("--relay", action="store_true", help="pass everything through to --bus")
    ap.add_argument("--no-route", action="store_true",
                    help="route nothing (the app's bus connection still survives a move)")
    a = ap.parse_args()
    if a.relay or a.no_route:
        a.route, a.flag, a.peer_bus = [], "/nonexistent", None
    elif not (a.peer_bus and a.flag):
        ap.error("--peer-bus and --flag are required (or --relay / --no-route)")
    a.route = a.route if a.route is not None else DEFAULT_ROUTES
    Router(a).serve(a.listen)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
