#!/usr/bin/env python3
"""KWin launcher for the nested Selkies session, with socket handover.

Replaces upstream's /kwin-xwayland.py; same path, so startwm_wayland.sh is
unchanged.

Upstream execs kwin_wayland directly. If KWin crashes, wayland-0 disappears
and every Wayland app dies with it. This launcher does what KDE's
kwin_wayland_wrapper (and wl-restart) do:

  - It owns the listening sockets and hands them to kwin_wayland:
      Wayland  $XDG_RUNTIME_DIR/wayland-0  (--socket/--wayland-fd)
      Xwayland /tmp/.X11-unix/X<n>         (--xwayland-fd)
  - It restarts kwin_wayland when it exits non-zero. Exit code 133 means
    "restart requested".
  - Before every (re)start it waits for the host compositor (Selkies'
    wayland-1) to accept connections. If Selkies dies, KWin dies with it;
    s6 restarts Selkies, and KWin follows as soon as wayland-1 is back.
    wayland-0 stays open the whole time, so reconnecting clients wait
    instead of failing. Crashes while the host is down don't count. The
    crash counter resets after 30 s of uptime, and it gives up after 10
    quick crashes in a row.
  - It logs to /tmp/kwin-xwayland.log; upstream discards the session's
    output.

Clients that reconnect survive a KWin restart. That means Qt >= 6.6 with
QT_WAYLAND_RECONNECT=1: LibreOffice, kded6, KDE apps (plasmashell opts out;
gm-respawn restarts it), and any app behind wl-keeper. X11 apps still die
with Xwayland.

The environment (WAYLAND_DISPLAY=wayland-1, i.e. Selkies' compositor, which
KWin nests in) comes from startwm_wayland.sh.
"""
import fcntl
import os
import signal
import shlex
import socket
import subprocess
import sys
import time

RUNTIME = os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG")
WL_NAME = "wayland-0"
DISPLAY_NUM = os.environ.get("DISPLAY", ":1").lstrip(":")


HOST = os.environ.get("WAYLAND_DISPLAY", "wayland-1")   # Selkies' compositor, which KWin nests in
HOST_PATH = HOST if HOST.startswith("/") else os.path.join(RUNTIME, HOST)


def log(msg):
    line = f"[kwin-xwayland {time.strftime('%H:%M:%S')}] {msg}"
    print(line, file=sys.stderr, flush=True)
    try:
        with open("/tmp/kwin-xwayland.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def wait_for_host(timeout=300):
    """Block until the host compositor accepts connections (True) or timeout (False)."""
    deadline, waited = time.time() + timeout, False
    while time.time() < deadline:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(HOST_PATH)
            s.close()
            if waited:
                log(f"host compositor {HOST_PATH} is back")
            return True
        except OSError:
            if not waited:
                log(f"waiting for host compositor {HOST_PATH}")
                waited = True
            time.sleep(0.25)
    return False


def listen_unix(path):
    if os.path.exists(path):
        os.remove(path)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)
    s.listen(128)
    os.set_inheritable(s.fileno(), True)
    return s


# libwayland convention: whoever owns $XDG_RUNTIME_DIR/<name> holds an flock on <name>.lock
lock = open(os.path.join(RUNTIME, WL_NAME + ".lock"), "a")
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
wl = listen_unix(os.path.join(RUNTIME, WL_NAME))
x11 = listen_unix(f"/tmp/.X11-unix/X{DISPLAY_NUM}")

ARGS = ["kwin_wayland", "--no-lockscreen",
        "--socket", WL_NAME, "--wayland-fd", str(wl.fileno()),
        "--xwayland", f"--xwayland-display=:{DISPLAY_NUM}", f"--xwayland-fd={x11.fileno()}"]
# Extra KWin arguments from the container's environment, for tests (e.g. "--output-count 2":
# two outputs, to test wl-keeper with desktops whose outputs differ).
ARGS += shlex.split(os.environ.get("GM_KWIN_ARGS", ""))

child = None
stopping = False


def on_term(signum, _frame):
    global stopping
    stopping = True
    if child and child.poll() is None:
        child.send_signal(signum)


signal.signal(signal.SIGTERM, on_term)
signal.signal(signal.SIGINT, on_term)

crashes = 0
while True:
    if not wait_for_host():
        log("host compositor did not come back within 300 s, giving up")
        break
    env = dict(os.environ, KWIN_RESTART_COUNT=str(crashes))
    started = time.time()
    child = subprocess.Popen(ARGS, pass_fds=(wl.fileno(), x11.fileno()), env=env)
    rc = child.wait()
    if stopping or rc == 0:
        break
    ran = time.time() - started
    crashes = 0 if (rc == 133 or ran > 30) else crashes + 1
    if crashes > 10:
        log(f"kwin_wayland exited with {rc}; {crashes} quick crashes in a row, giving up")
        break
    log(f"kwin_wayland exited with {rc} after {ran:.1f}s; restarting (quick crash #{crashes}), sockets kept")
    time.sleep(0.2)
sys.exit(0 if stopping else 1)
