#!/usr/bin/env python3
"""kwin-windows [QUERY]   list windows:  <id>\\t<caption>
kwin-activate QUERY      activate (raise + focus) the first window matching QUERY

Wayland replacements for `wmctrl -l` and `xdotool search --name Q windowactivate`.

They use KWin's window search, the D-Bus interface behind KRunner's window
results: org.kde.KWin /WindowsRunner org.kde.krunner1. Match(query) finds
windows by caption or app name; Run(id) activates one. KWin's focus-stealing
prevention does not apply, unlike windows launched from a shell without an
activation token, which open in the background.

With no QUERY, kwin-windows lists every window (KRunner's "window" keyword).
Run as the desktop user. The session bus address is taken from plasmashell
when DBUS_SESSION_BUS_ADDRESS is not set (e.g. under `podman exec`).
"""
import os
import subprocess
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402


def session_bus():
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        pid = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "plasmashell"],
                             capture_output=True, text=True).stdout.split()
        if not pid:
            sys.exit("no plasmashell session found for this user")
        with open(f"/proc/{pid[0]}/environ", "rb") as f:
            for kv in f.read().split(b"\0"):
                if kv.startswith(b"DBUS_SESSION_BUS_ADDRESS="):
                    os.environ["DBUS_SESSION_BUS_ADDRESS"] = kv.split(b"=", 1)[1].decode()
    return Gio.bus_get_sync(Gio.BusType.SESSION, None)


def call(bus, method, args, reply_type):
    return bus.call_sync("org.kde.KWin", "/WindowsRunner", "org.kde.krunner1", method,
                         args, GLib.VariantType(reply_type) if reply_type else None,
                         Gio.DBusCallFlags.NONE, 5000, None)


def match(bus, query):
    res = call(bus, "Match", GLib.Variant("(s)", (query,)), "(a(sssida{sv}))").unpack()[0]
    # (id, text, icon, type, relevance, properties); window results have ids like "0_{uuid}"
    return [(m[0], m[1]) for m in res if m[0].startswith("0_")]


def main():
    activate = os.path.basename(sys.argv[0]) == "kwin-activate"
    query = " ".join(sys.argv[1:])
    if activate and not query:
        sys.exit("usage: kwin-activate QUERY")
    bus = session_bus()
    wins = match(bus, query or "window")
    if activate:
        if not wins:
            sys.exit(f"kwin-activate: no window matches {query!r}")
        call(bus, "Run", GLib.Variant("(ss)", (wins[0][0], "")), None)
        print(f"{wins[0][0]}\t{wins[0][1]}")
    else:
        for wid, caption in wins:
            print(f"{wid}\t{caption}")


if __name__ == "__main__":
    main()
