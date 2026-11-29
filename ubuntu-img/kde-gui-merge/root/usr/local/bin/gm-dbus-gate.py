#!/usr/bin/env python3
"""gm-dbus-gate: a D-Bus proxy for the agent that refuses calls into a locked app.

  gm-dbus-gate --listen SOCKET --bus ADDRESS --app-exe PATTERN [--app-exe ...] --flag FILE
  gm-dbus-gate --listen SOCKET --bus ADDRESS --app-tree FILE=PATTERN [--app-tree ...]

The agent's processes talk to SOCKET instead of the real bus:
  - DBUS_SESSION_BUS_ADDRESS=unix:path=... for the session bus;
  - AT_SPI_BUS_ADDRESS=unix:path=... for the accessibility bus.

Everything is passed through, except while FILE exists (gm-lockd's hook creates
it while the human holds the app): then a method call addressed to any bus name
owned by a process whose executable matches PATTERN (e.g. soffice*) is not
forwarded. The agent gets org.freedesktop.DBus.Error.AccessDenied back instead.
That covers AT-SPI actions (DoAction, EditableText, GrabFocus...) and reads,
and any direct D-Bus calls into the app. Calls to everything else (KWin, the
registry, notifications...) keep working, and the agent's connection is never
dropped when the lock flips.

--app-tree FILE=PATTERN is the form for apps started with gm-shared-app (as
gm-pair-session does). Their bus connections are made by gm-shared-app's bus
routers, so the owner of the app's names is a router process, not the app's
executable. A name is the app's if its owner, or any ancestor of its owner,
has a command line matching PATTERN (fnmatch on the arguments joined by
spaces, e.g. "*gm-shared-app writer *"). Calls to it are refused while FILE
exists. Repeat it for each shared app, each with its own flag.

Why not xdg-dbus-proxy: its policy is fixed per instance (a flip means
restarting it and dropping the agent's connections), and it can't allow or
deny by unique name. On the accessibility bus, apps only have unique names.

Enforcement is only as strong as the agent's sandbox: the agent must be given
only the gate addresses, not the real bus sockets.

Wire handling:
  - The SASL handshake is passed through line by line until the client's
    BEGIN. After that, both directions are framed into whole messages (so an
    injected error never splits a message).
  - Unix fds travel with the message whose UNIX_FDS header field claims them.
"""
import argparse
import collections
import fnmatch
import os
import socket
import struct
import sys
import threading
import time

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

METHOD_CALL, METHOD_RETURN = 1, 2
NO_REPLY_EXPECTED = 0x1
F_PATH, F_INTERFACE, F_MEMBER, F_ERROR, F_REPLY_SERIAL, F_DEST, F_SENDER, F_SIG, F_FDS = 1, 2, 3, 4, 5, 6, 7, 8, 9


def log(msg):
    print(f"[gm-dbus-gate {time.time():.3f}] {msg}", flush=True)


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


def parse(msg):
    """Header of one complete D-Bus message -> (type, flags, serial, fields)."""
    e = "<" if msg[0:1] == b"l" else ">"
    mtype, flags = msg[1], msg[2]
    serial, flen = struct.unpack_from(e + "II", msg, 8)
    pos, end, fields = 16, 16 + flen, {}
    while pos < end:
        pos = (pos + 7) & ~7
        code, siglen = msg[pos], msg[pos + 1]
        sig = msg[pos + 2:pos + 2 + siglen].decode()
        pos += 3 + siglen
        if sig in ("s", "o"):
            pos = (pos + 3) & ~3
            n = struct.unpack_from(e + "I", msg, pos)[0]
            fields[code] = msg[pos + 4:pos + 4 + n].decode(errors="replace")
            pos += 5 + n
        elif sig == "g":
            n = msg[pos]
            fields[code] = msg[pos + 1:pos + 1 + n].decode()
            pos += 2 + n
        elif sig == "u":
            pos = (pos + 3) & ~3
            fields[code] = struct.unpack_from(e + "I", msg, pos)[0]
            pos += 4
        else:
            break
    return mtype, flags, serial, fields


def message_len(buf):
    """Length of the first complete message in buf, or 0 if incomplete."""
    if len(buf) < 16:
        return 0
    e = "<" if buf[0:1] == b"l" else ">"
    body_len = struct.unpack_from(e + "I", buf, 4)[0]
    flen = struct.unpack_from(e + "I", buf, 12)[0]
    total = ((16 + flen + 7) & ~7) + body_len
    return total if len(buf) >= total else 0


def error_reply(reply_serial, sender, dest, text, serial):
    m = bytearray(b"l\x03\x01\x01") + bytearray(12)  # little endian, ERROR, NO_REPLY_EXPECTED, v1

    def pad(n):
        m.extend(b"\0" * (-len(m) % n))

    def field(code, sig, value):
        pad(8)
        m.extend(bytes([code, 1]) + sig.encode() + b"\0")
        if sig == "u":
            pad(4)
            m.extend(struct.pack("<I", value))
        elif sig == "g":
            m.extend(bytes([len(value)]) + value.encode() + b"\0")
        else:
            pad(4)
            b = value.encode()
            m.extend(struct.pack("<I", len(b)) + b + b"\0")

    field(F_REPLY_SERIAL, "u", reply_serial)
    field(F_ERROR, "s", "org.freedesktop.DBus.Error.AccessDenied")
    field(F_SENDER, "s", sender)
    field(F_SIG, "g", "s")
    if dest:
        field(F_DEST, "s", dest)
    flen = len(m) - 16
    pad(8)
    b = text.encode()
    body = struct.pack("<I", len(b)) + b + b"\0"
    struct.pack_into("<III", m, 4, len(body), serial, flen)
    return bytes(m) + body


class Gate:
    def __init__(self, a):
        self.bus_address = a.bus
        # rules: (flag, "exe" | "tree", pattern)
        self.rules = [(a.flag, "exe", p) for p in a.app_exe or []]
        for spec in a.app_tree or []:
            flag, _, pattern = spec.partition("=")
            self.rules.append((flag, "tree", pattern))
        self.target = sockaddr(a.bus)
        self.blocked = {}           # bus name -> the flags that gate it
        self.serials = iter(range(0x7FFF0000, 0xFFFFFFFF))
        threading.Thread(target=self.watch_names, daemon=True).start()

    def gated(self, dest):
        return any(os.path.exists(f) for f in self.blocked.get(dest, ()))

    def flags_for(self, pid):
        if pid == os.getpid():                       # our own connection (our command line holds the patterns)
            return frozenset()
        exe, chain = None, []
        try:
            exe = os.path.basename(os.readlink(f"/proc/{pid}/exe"))
        except OSError:
            pass
        if any(kind == "tree" for _, kind, _ in self.rules):
            p = pid
            while p > 1 and len(chain) < 64:         # the owner and its ancestors
                try:
                    with open(f"/proc/{p}/cmdline", "rb") as f:
                        chain.append(f.read().replace(b"\0", b" ").decode(errors="replace").strip())
                    with open(f"/proc/{p}/stat") as f:
                        p = int(f.read().rsplit(")", 1)[1].split()[1])
                except (OSError, ValueError, IndexError):
                    break
        return frozenset(flag for flag, kind, pat in self.rules
                         if (kind == "exe" and exe and fnmatch.fnmatch(exe, pat)) or
                         (kind == "tree" and any(fnmatch.fnmatch(c, pat) for c in chain)))

    def watch_names(self):
        """Every second: which bus names belong to a gated app's processes, and under which flags?"""
        conn = None
        while True:
            try:
                if conn is None or conn.is_closed():
                    conn = Gio.DBusConnection.new_for_address_sync(
                        self.bus_address, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
                        Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
                names = conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                       "ListNames", None, GLib.VariantType("(as)"), 0, 2000, None).unpack()[0]
                found = {}
                for n in names:
                    try:
                        pid = conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                             "GetConnectionUnixProcessID", GLib.Variant("(s)", (n,)),
                                             GLib.VariantType("(u)"), 0, 2000, None).unpack()[0]
                    except Exception:
                        continue
                    flags = self.flags_for(pid)
                    if flags:
                        found[n] = flags
                if found != self.blocked:
                    log(f"app names on {self.bus_address.split(',')[0]}: "
                        + ", ".join(f"{n} ({' '.join(sorted(os.path.basename(x) for x in fl))})"
                                    for n, fl in sorted(found.items())))
                self.blocked = found
            except Exception as e:
                log(f"name watch: {e}")
                conn = None
            time.sleep(1)

    def serve(self, listen):
        if os.path.exists(listen):
            os.unlink(listen)
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(listen)
        srv.listen(64)
        log(f"listening on {listen} -> {self.bus_address}; rules (flag, kind, pattern): {self.rules}")
        while True:
            c, _ = srv.accept()
            threading.Thread(target=self.connection, args=(c,), daemon=True).start()

    def connection(self, client):
        bus = socket.socket(socket.AF_UNIX)
        try:
            bus.connect(self.target)
        except OSError as e:
            log(f"cannot reach bus: {e}")
            client.close()
            return
        st = {"begun": threading.Event(), "name": None, "wlock": threading.Lock()}
        threading.Thread(target=self.bus_to_client, args=(bus, client, st), daemon=True).start()
        self.client_to_bus(client, bus, st)

    @staticmethod
    def recv(sock, fdq):
        data, fds, _, _ = socket.recv_fds(sock, 65536, 64)
        fdq.extend(fds)
        return data

    @staticmethod
    def send(sock, msg, fdq, nfds):
        fds = [fdq.popleft() for _ in range(min(nfds, len(fdq)))]
        try:
            if fds:
                socket.send_fds(sock, [msg], fds)
            else:
                sock.sendall(msg)
        finally:
            for fd in fds:
                os.close(fd)

    def client_to_bus(self, client, bus, st):
        buf, fdq = b"", collections.deque()
        try:
            while not st["begun"].is_set():  # SASL: forward whole lines until BEGIN
                data = self.recv(client, fdq)
                if not data:
                    return
                buf += data
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    bus.sendall(line + b"\r\n")
                    if line.lstrip(b"\0") == b"BEGIN":
                        st["begun"].set()
                        break
            while True:
                n = message_len(buf)
                while n:
                    msg, buf = buf[:n], buf[n:]
                    mtype, flags, serial, f = parse(msg)
                    dest = f.get(F_DEST)
                    if mtype == METHOD_CALL and dest in self.blocked and self.gated(dest):
                        for _ in range(min(f.get(F_FDS, 0), len(fdq))):
                            os.close(fdq.popleft())
                        what = f"{f.get(F_INTERFACE, '')}.{f.get(F_MEMBER, '')} {f.get(F_PATH, '')}"
                        log(f"DENY {st['name']} -> {dest}: {what}")
                        if not flags & NO_REPLY_EXPECTED:
                            err = error_reply(serial, dest, st["name"],
                                              "gui-merge: the app is held by the human (gm-lockd)", next(self.serials))
                            with st["wlock"]:
                                client.sendall(err)
                    else:
                        self.send(bus, msg, fdq, f.get(F_FDS, 0))
                    n = message_len(buf)
                data = self.recv(client, fdq)
                if not data:
                    return
                buf += data
        except OSError:
            pass
        finally:
            for s in (client, bus):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def bus_to_client(self, bus, client, st):
        buf, fdq = b"", collections.deque()
        try:
            while True:
                data = self.recv(bus, fdq)
                if not data:
                    return
                if not st["begun"].is_set():  # SASL replies: pass through
                    with st["wlock"]:
                        client.sendall(data)
                    continue
                buf += data
                n = message_len(buf)
                while n:
                    msg, buf = buf[:n], buf[n:]
                    mtype, _, _, f = parse(msg)
                    if st["name"] is None and mtype == METHOD_RETURN and f.get(F_SIG) == "s":
                        e = "<" if msg[0:1] == b"l" else ">"
                        body = msg[n - struct.unpack_from(e + "I", msg, 4)[0]:]
                        ln = struct.unpack_from(e + "I", body, 0)[0]
                        st["name"] = body[4:4 + ln].decode()  # our unique name (reply to Hello)
                    with st["wlock"]:
                        self.send(client, msg, fdq, f.get(F_FDS, 0))
                    n = message_len(buf)
        except OSError:
            pass
        finally:
            for s in (client, bus):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", required=True)
    ap.add_argument("--bus", required=True, help="real bus address, e.g. $DBUS_SESSION_BUS_ADDRESS")
    ap.add_argument("--app-exe", action="append", help="fnmatch on /proc/PID/exe basename (with --flag)")
    ap.add_argument("--flag", help="--app-exe's names are gated while this file exists")
    ap.add_argument("--app-tree", action="append",
                    help="FILE=PATTERN: names whose owner or an ancestor has a command line matching PATTERN "
                         "are gated while FILE exists")
    a = ap.parse_args()
    if a.app_exe and not a.flag:
        ap.error("--app-exe needs --flag")
    Gate(a).serve(a.listen)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
