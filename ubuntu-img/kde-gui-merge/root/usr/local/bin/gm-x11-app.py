#!/usr/bin/env python3
"""gm-x11-app: run an X11 app inside its own rootful Xwayland, as one Wayland window.

  gm-x11-app [--geometry 1280x800] [--no-shm] -- COMMAND [ARGS...]

wl-keeper moves Wayland clients. An X11 app isn't one, so it gets its own X
server: a rootful Xwayland (-decorate: one window with a title bar) that is
a client of $WAYLAND_DISPLAY (the app's keeper, under gm-shared-app). The X
server and the app move together. Inside it, openbox manages the app's
windows (focus, title bars, dialogs). The X server listens only on its
/tmp/.X11-unix socket (no abstract socket), which the agent's sandbox
doesn't see.

COMMAND runs with DISPLAY set, without WAYLAND_DISPLAY (so toolkits pick
X11). When it exits, the X server is stopped.

--no-shm disables MIT-SHM. Its SysV segments live in the container's IPC
namespace, so CRIU can't move a tree that maps them; apps fall back to plain
image transfers.
"""
import argparse
import os
import shutil
import signal
import subprocess
import sys
import time


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--geometry", default="1280x800")
    ap.add_argument("--no-shm", action="store_true",
                    help="no MIT-SHM: its SysV segments can't be moved by CRIU without the IPC namespace")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd:
        ap.error("COMMAND required")
    n = next(n for n in range(10, 100)
             if not os.path.exists(f"/tmp/.X11-unix/X{n}") and not os.path.exists(f"/tmp/.X{n}-lock"))
    xw = subprocess.Popen(["Xwayland", f":{n}", "-geometry", a.geometry, "-decorate", "-noreset",
                           "-nolisten", "local", "-nolisten", "tcp"] + (["-extension", "MIT-SHM"] if a.no_shm else []))
    for _ in range(100):
        if os.path.exists(f"/tmp/.X11-unix/X{n}") or xw.poll() is not None:
            break
        time.sleep(0.1)
    if xw.poll() is not None:
        sys.exit(f"gm-x11-app: Xwayland :{n} exited ({xw.returncode})")
    env = dict(os.environ, DISPLAY=f":{n}", GDK_BACKEND="x11", QT_QPA_PLATFORM="xcb")
    env.pop("WAYLAND_DISPLAY", None)
    wm = None
    if shutil.which("openbox"):     # without a window manager, X focus follows the pointer
        wm = subprocess.Popen(["openbox", "--sm-disable", "--config-file", "/etc/xdg/openbox/rc.xml"], env=env)
        time.sleep(0.3)
    app = subprocess.Popen(cmd, env=env)
    signal.signal(signal.SIGTERM, lambda *_: app.terminate())
    rc = app.wait()
    if wm:
        wm.terminate()
    xw.terminate()
    try:
        xw.wait(5)
    except subprocess.TimeoutExpired:
        xw.kill()
    sys.exit(rc)


if __name__ == "__main__":
    main()
