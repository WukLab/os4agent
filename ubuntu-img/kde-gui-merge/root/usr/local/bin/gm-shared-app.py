#!/usr/bin/env python3
"""gm-shared-app: start an app the way a shared app runs, as one process tree.

  gm-shared-app NAME [--upstream PATH]... [--peer-bus ADDRESS] [--flag FILE] -- COMMAND [ARGS...]

Starts, as its own children:
  - wl-keeper   listening on $XDG_RUNTIME_DIR/app-NAME (control: app-NAME.ctl),
                upstreams --upstream (default: this desktop's wayland-0);
  - gm-dbus-route  on /tmp/dbus-gm-route-NAME, home bus = this desktop's session
                bus, routing to --peer-bus while --flag exists (default flag
                $XDG_RUNTIME_DIR/gm-gate-NAME; without --peer-bus nothing is
                routed, but the app's bus connection still survives a move);
  - a second gm-dbus-route (--no-route) on /tmp/dbus-gm-a11y-NAME in front of
    the accessibility (AT-SPI) bus, so the app's a11y connection, and its
    registration with the AT-SPI registry, also survive a move;
  - a third (--no-route) on /tmp/dbus-gm-system-NAME in front of the system
    bus, if there is one: apps such as Chromium abort when a bus connection
    they hold drops (UPower, logind);
  - COMMAND, with WAYLAND_DISPLAY, DBUS_SESSION_BUS_ADDRESS,
    AT_SPI_BUS_ADDRESS and DBUS_SYSTEM_BUS_ADDRESS pointing at them.
It waits for COMMAND and then stops the keeper and the routers.

Before it starts them, a socket left at one of their paths by an earlier run that was killed
(SIGKILL, a crash: nothing removed it) is removed, if nothing listens on it (/proc/net/unix).
Otherwise its file would pass for a ready keeper or router, and COMMAND, started at once, would
find nobody there (VLC, Konsole and the like then exit at start). A socket something listens on
is left as it is.

One tree is what Path A needs: CRIU dumps the app together with its keeper
and routers (gm-shared-app is the subtree root). After a restore on another
desktop, the keeper re-attaches to that desktop's KWin, and the routers
reconnect to that desktop's buses. The app needs no reconnect code of its own.
Start it with gm-run so the tree is inside the container's process tree.
"""
import argparse
import os
import signal
import stat
import subprocess
import sys
import time

BIN = os.path.dirname(os.path.abspath(__file__))


def a11y_address():
    """The session's AT-SPI bus address (org.a11y.Bus.GetAddress), or None."""
    try:
        out = subprocess.run(["gdbus", "call", "--session", "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus",
                              "--method", "org.a11y.Bus.GetAddress"], capture_output=True, text=True, timeout=5)
        addr = out.stdout.strip()
        return addr[2:-3] if out.returncode == 0 and addr.startswith("('") else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def listening(path):
    """Whether a Unix socket listens at PATH, in this network namespace (/proc/net/unix: its Flags
    has __SO_ACCEPTCON, 0x10000). True when that can't be read: the socket is then left alone."""
    try:
        with open("/proc/net/unix") as f:
            next(f, None)
            for line in f:
                x = line.split()
                if len(x) >= 8 and x[7] == path and int(x[3], 16) & 0x10000:
                    return True
    except (OSError, ValueError):
        return True
    return False


def clear_stale(paths):
    """Remove each of PATHS that is a socket nothing listens on (a killed run's); the ones removed."""
    gone = []
    for p in paths:
        try:
            if stat.S_ISSOCK(os.lstat(p).st_mode) and not listening(p):
                os.unlink(p)
                gone.append(p)
        except FileNotFoundError:
            pass
    return gone


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name")
    ap.add_argument("--upstream", action="append")
    ap.add_argument("--peer-bus")
    ap.add_argument("--flag")
    argv = sys.argv[1:]
    if "--" not in argv:            # the options may come before or after NAME; COMMAND after "--"
        ap.error("usage: gm-shared-app NAME [options] -- COMMAND [ARGS...]")
    cut = argv.index("--")
    a, cmd = ap.parse_args(argv[:cut]), argv[cut + 1:]
    if not cmd:
        ap.error("COMMAND required")
    run = os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG")
    ups = a.upstream or [os.path.join(run, "wayland-0")]
    app_sock, ctl = f"app-{a.name}", os.path.join(run, f"app-{a.name}.ctl")
    route = f"/tmp/dbus-gm-route-{a.name}"
    flag = a.flag or os.path.join(run, f"gm-gate-{a.name}")
    home = os.environ["DBUS_SESSION_BUS_ADDRESS"]

    def tool(name):
        path = os.path.join(BIN, name)
        if not os.path.exists(path):    # NAME.py where it isn't installed (the source tree, a copy of it)
            path += ".py"
        return [sys.executable, path]

    kids = []
    try:
        run_app(a, cmd, kids, tool, run, ups, app_sock, ctl, route, flag, home)
    finally:                        # the keeper and routers never outlive the app
        for k in kids:
            if k.poll() is None:
                k.terminate()


def run_app(a, cmd, kids, tool, run, ups, app_sock, ctl, route, flag, home):
    gone = clear_stale([os.path.join(run, app_sock), ctl, route, f"/tmp/dbus-gm-a11y-{a.name}",
                        f"/tmp/dbus-gm-system-{a.name}"])
    if gone:
        print(f"[gm-shared-app] removed stale sockets: {' '.join(gone)}", file=sys.stderr, flush=True)
    kids.append(subprocess.Popen(tool("wl-keeper") + ["-c", ctl, os.path.join(run, app_sock), *ups]))
    route_args = ["--listen", route, "--bus", home]
    route_args += ["--peer-bus", a.peer_bus, "--flag", flag] if a.peer_bus else ["--no-route"]
    kids.append(subprocess.Popen(tool("gm-dbus-route") + route_args))
    env = dict(os.environ, WAYLAND_DISPLAY=app_sock, DBUS_SESSION_BUS_ADDRESS=f"unix:path={route}")
    a11y = a11y_address()
    if a11y:
        a11y_route = f"/tmp/dbus-gm-a11y-{a.name}"
        kids.append(subprocess.Popen(tool("gm-dbus-route") + ["--no-route", "--listen", a11y_route, "--bus", a11y]))
        env["AT_SPI_BUS_ADDRESS"] = f"unix:path={a11y_route}"
    system = os.environ.get("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/run/dbus/system_bus_socket")
    sys_route = None
    if system.startswith("unix:path=") and os.path.exists(system[len("unix:path="):].split(",")[0]):
        sys_route = f"/tmp/dbus-gm-system-{a.name}"
        kids.append(subprocess.Popen(tool("gm-dbus-route") + ["--no-route", "--listen", sys_route, "--bus", system]))
        env["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={sys_route}"
    for _ in range(50):
        if os.path.exists(os.path.join(run, app_sock)) and os.path.exists(route) and \
                (not a11y or os.path.exists(a11y_route)) and (not sys_route or os.path.exists(sys_route)):
            break
        time.sleep(0.1)
    app = subprocess.Popen(cmd, env=env)
    signal.signal(signal.SIGTERM, lambda *_: app.terminate())
    rc = app.wait()
    for k in kids:
        k.terminate()
    kids.clear()
    sys.exit(rc)


if __name__ == "__main__":
    main()
