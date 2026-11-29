#!/usr/bin/env python3
"""gm-lock-ui: what gm-lockd decided, visible on a desktop.

  gm-lock-ui --as human|agent [--interval SECONDS]

Polls gm-lockd (GM_LOCK_SOCKET, default /gm-lock/lockd.sock) and shows each
change of hands on this desktop's session bus.

--as human (the human's desktop):
  - a tray icon per app the human holds: "You have <app>. Click to give it
    back to the agent." Clicking it releases the app (gm-lock release);
  - a notification when an app arrives, and when a lease returns it.

--as agent (the agent's desktop):
  - a notification on every change: "<app>: the human has taken it. Your
    input to it is refused until they give it back." and "<app> is back".
    The agent sees it in its next screenshot. The fenced pyautogui shim
    refuses input with the same reason (LockHeld).
"""
import argparse
import json
import os
import socket
import time

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

SOCK = os.environ.get("GM_LOCK_SOCKET", "/gm-lock/lockd.sock")
SNI_XML = """<node><interface name="org.kde.StatusNotifierItem">
  <property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
  <property name="IconName" type="s" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
  <signal name="NewToolTip"/>
</interface></node>"""


def log(msg):
    print(f"[gm-lock-ui {time.time():.3f}] {msg}", flush=True)


def lockd(req):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(10)
    s.connect(SOCK)
    s.sendall((json.dumps(req) + "\n").encode())
    buf = b""
    while not buf.endswith(b"\n"):
        d = s.recv(65536)
        if not d:
            break
        buf += d
    s.close()
    return json.loads(buf)


class TrayItem:
    """One tray icon: "you have APP", click to give it back. Its own bus connection: Plasma's
    tray drops an item when the connection that registered it goes away."""

    def __init__(self, ui, app):
        self.ui, self.app = ui, app
        tip = f"You have {app}. Click to give it back to the agent."
        self.props = {
            "Category": GLib.Variant("s", "ApplicationStatus"), "Id": GLib.Variant("s", f"gm-lock-{app}"),
            "Title": GLib.Variant("s", f"{app}: yours"), "Status": GLib.Variant("s", "NeedsAttention"),
            "IconName": GLib.Variant("s", "object-unlocked"), "ItemIsMenu": GLib.Variant("b", False),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("object-unlocked", [], f"{app}: yours", tip))}
        addr = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
        self.conn = Gio.DBusConnection.new_for_address_sync(
            addr, Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None)
        self.conn.register_object("/StatusNotifierItem", ui.sni_iface, self.call, self.get, None)
        self.conn.call_sync("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                            "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                            GLib.Variant("(s)", (self.conn.get_unique_name(),)), None, 0, -1, None)
        log(f"tray: {app} (click to give back) as {self.conn.get_unique_name()}")

    def call(self, conn, sender, path, iface, method, params, inv):
        inv.return_value(None)
        if method == "Activate":
            r = lockd({"op": "release", "app": self.app, "who": "human"})
            log(f"tray click: release {self.app}: {r}")
            GLib.idle_add(lambda: self.ui.poll() and False)

    def get(self, conn, sender, path, iface, prop):
        return self.props[prop]

    def remove(self):
        self.conn.close_sync(None)
        log(f"tray: {self.app} removed")


class UI:
    def __init__(self, a):
        self.who = a.who
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sni_iface = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        self.owners, self.tray = {}, {}
        GLib.timeout_add(int(a.interval * 1000), self.poll)
        self.poll()

    def notify(self, summary, body, icon):
        try:
            self.bus.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                               "org.freedesktop.Notifications", "Notify",
                               GLib.Variant("(susssasa{sv}i)", ("gui-merge", 0, icon, summary, body, [], {}, 8000)),
                               None, 0, 5000, None)
        except GLib.Error as e:
            log(f"notify: {e.message}")
        log(f"notification: {summary} / {body}")

    def poll(self):
        try:
            apps = lockd({"op": "status"}).get("apps", {})
        except (OSError, ValueError) as e:
            log(f"gm-lockd unreachable: {e}")
            return True
        for app, st in apps.items():
            owner, prev = st.get("owner"), self.owners.get(app)
            self.owners[app] = owner
            if self.who == "human":
                if owner == "human" and app not in self.tray:
                    self.tray[app] = TrayItem(self, app)
                    if prev is not None:
                        lease = st.get("lease_until")
                        more = f" until {time.strftime('%H:%M:%S', time.localtime(lease))}" if lease else ""
                        self.notify(f"{app} is yours{more}", "The agent can't use it until you give it back: "
                                    "click its tray icon.", "object-unlocked")
                elif owner != "human" and app in self.tray:
                    self.tray.pop(app).remove()
                    if prev == "human":
                        self.notify(f"{app} went back to the agent", "", "object-locked")
            elif prev is not None and owner != prev:
                if owner == "human":
                    self.notify(f"{app}: the human has taken it",
                                "Your input to it is refused until they give it back. Work on something else, "
                                "then look again.", "object-locked")
                else:
                    self.notify(f"{app} is back", "The human gave it back; take a fresh screenshot before "
                                "acting on it.", "object-unlocked")
        return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as", dest="who", choices=["human", "agent"], required=True)
    ap.add_argument("--interval", type=float, default=1.0)
    a = ap.parse_args()
    UI(a)
    log(f"watching {SOCK} as the {a.who}")
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
