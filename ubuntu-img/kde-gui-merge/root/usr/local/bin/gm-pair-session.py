#!/usr/bin/env python3
"""gm-pair-session: this desktop's half of an agent/human pair, started with the Plasma session.

gm-pair (on the host) starts two desktops from this image, with GM_ROLE=agent
or GM_ROLE=human and the pair's config at /etc/gm/pair/pair.json.
/custom-cont-init.d/50-gm-pair (gm-pair-setup) then adds this to the
session's autostart. It runs inside the session, so everything it starts is
in the container's process tree (as tfork needs) and has the session's
environment. Without GM_ROLE or the config it exits at once.

The agent's desktop (GM_ROLE=agent), where the shared apps run:
  - each shared app with gm-shared-app: the app, its wl-keeper (control
    $XDG_RUNTIME_DIR/app-NAME.ctl; upstream 0 is this desktop's KWin,
    upstream 1 the human's), and its session-bus and AT-SPI routers
    (routing to the human's bus relay while the human holds it);
  - gm-audio-route per app: its sound follows the holder;
  - the agent's gates: gm-dbus-gate on the session bus and on the AT-SPI bus
    ($XDG_RUNTIME_DIR/gate-session.sock, gate-a11y.sock), refusing calls
    into an app while its flag ($XDG_RUNTIME_DIR/gm-gate-NAME, set by
    gm-lockd's hook) exists; gm-uno-gate for an app with uno = true
    (LibreOffice then accepts UNO only on a private pipe);
  - gm-lock-ui --as agent: notices of each change of hands;
  - a control socket, $XDG_RUNTIME_DIR/gm-pair.sock, the "starter":
      {"op": "start", "app": NAME, "files": [...]}  start it (with the files),
                                                    or open the files in it
      {"op": "status"}
    gm-pair-launch uses it for this desktop's launchers, and gm-lockd
    (through the host's mount of this runtime dir) when the human launches
    an app that isn't running.
Apps with autostart = true (the default) start with the session. An app
that exits isn't restarted: it starts again from a launcher on either
desktop. If this process dies, gm-respawn restarts it, and it takes over
the apps still running.

The human's desktop (GM_ROLE=human):
  - gm-dbus-route --relay at $XDG_RUNTIME_DIR/bus-relay (the agent's
    desktop sees it at /peer/B-xdg/bus-relay): the shared apps'
    notifications, portals and tray icons reach this desktop through it;
  - PulseAudio also listening at $XDG_RUNTIME_DIR/pulse-native, for the
    apps' sound;
  - gm-lock-ui --as human: the give-back tray icons and notices.

Helpers are restarted if they die. Logs: /tmp/gm-pair-*.log, and this
process's own in /tmp/gm-respawn-gm-pair-session.log.
"""
import ctypes
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

BIN = os.path.dirname(os.path.abspath(__file__))
CONF = os.environ.get("GM_PAIR_CONF", "/etc/gm/pair/pair.json")
RUN = os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG")
PEER = "/peer/B-xdg"                      # the human's runtime dir, as the agent's desktop sees it
UNO_PIPE = "gm-lo-real"
_libc = ctypes.CDLL(None, use_errno=True)


def log(msg):
    print(f"[gm-pair-session {time.time():.3f}] {msg}", flush=True)


def die_with_parent():
    _libc.prctl(1, signal.SIGTERM)        # PR_SET_PDEATHSIG: a helper goes when this process goes


def tool(name):
    path = os.path.join(BIN, name)
    if not os.path.exists(path):        # NAME.py where it isn't installed (the source tree, a copy of it)
        path += ".py"
    return [sys.executable, path]


def logfile(name):
    return open(f"/tmp/gm-pair-{name}.log", "ab")


class Helper:
    """A long-lived helper, restarted when it exits (backing off 1, 2, 4 ... 10 s)."""

    def __init__(self, name, argv, env=None):
        self.name, self.argv, self.env = name, argv, env
        self.proc, self.stopping = None, False
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        wait = 1
        while not self.stopping:
            t0 = time.time()
            with logfile(self.name) as out:
                self.proc = subprocess.Popen(self.argv, env=self.env, stdin=subprocess.DEVNULL, stdout=out,
                                             stderr=subprocess.STDOUT, preexec_fn=die_with_parent)
            log(f"{self.name}: started (pid {self.proc.pid})")
            rc = self.proc.wait()
            if self.stopping:
                break
            wait = 1 if time.time() - t0 > 30 else min(wait * 2, 10)
            log(f"{self.name}: exited {rc}; again in {wait}s")
            time.sleep(wait)

    def stop(self):
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


def shared_app_pids(name):
    """Processes running `gm-shared-app NAME` (left by an earlier gm-pair-session)."""
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == os.getpid():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        for i, a in enumerate(args[:-1]):
            if a.endswith((b"/gm-shared-app", b"/gm-shared-app.py")) and args[i + 1] == name.encode():
                out.append(int(d))
    return out


class SharedApp:
    def __init__(self, c):
        self.name, self.command = c["name"], list(c["command"])
        self.uno, self.x11, self.extra_env = c.get("uno", False), c.get("x11"), c.get("env") or {}
        self.autostart = c.get("autostart", True)
        self.flag = os.path.join(RUN, f"gm-gate-{self.name}")
        self.proc, self.pid, self.audio = None, None, None
        self.lock = threading.Lock()
        for pid in shared_app_pids(self.name):          # still running from before a restart of ours
            self.pid = pid
            log(f"{self.name}: running already (pid {pid}); taking it over")
            self.start_audio()

    def running(self):
        if self.proc is not None:
            return self.proc.poll() is None
        return self.pid is not None and self.pid in shared_app_pids(self.name)

    def env(self):
        env = dict(os.environ)
        for k in ("QT_WAYLAND_RECONNECT", "DISPLAY"):  # the keeper does the reconnecting; no X11
            env.pop(k, None)
        env.update(QT_QPA_PLATFORM="wayland", GDK_BACKEND="wayland", MOZ_ENABLE_WAYLAND="1")
        env.update({k: str(v) for k, v in self.extra_env.items()})
        return env

    def argv(self, files, first=True):
        cmd = list(self.command)
        if self.uno and first:                           # UNO only on the private pipe; the agent uses gm-uno-gate
            cmd.insert(1, f"--accept=pipe,name={UNO_PIPE};urp;")
        cmd += files
        if self.x11:
            cmd = tool("gm-x11-app") + ["--geometry", self.x11, "--"] + cmd
        return cmd

    def start(self, files):
        with self.lock:
            if self.running():
                if files:
                    return self.open(files)
                return {"ok": True, "started": False}
            argv = tool("gm-shared-app") + [
                self.name, "--upstream", os.path.join(RUN, "wayland-0"), "--upstream", os.path.join(PEER, "wayland-0"),
                "--peer-bus", f"unix:path={PEER}/bus-relay", "--flag", self.flag, "--"] + self.argv(files)
            with logfile(f"app-{self.name}") as out:
                self.proc = subprocess.Popen(argv, env=self.env(), stdin=subprocess.DEVNULL, stdout=out,
                                             stderr=subprocess.STDOUT, start_new_session=True)
            self.pid = self.proc.pid
            log(f"{self.name}: started (pid {self.pid}): {' '.join(self.argv(files))}")
            self.start_audio()
            threading.Thread(target=self.wait, args=(self.proc,), daemon=True).start()
            return {"ok": True, "started": True, "pid": self.pid}

    def wait(self, proc):
        rc = proc.wait()
        log(f"{self.name}: exited {rc}")
        with self.lock:
            if self.proc is proc:
                self.proc = self.pid = None
                if self.audio:
                    self.audio.stop()
                    self.audio = None

    def start_audio(self):
        self.audio = Helper(f"audio-{self.name}", tool("gm-audio-route") + [
            "--flag", self.flag, "--keeper", os.path.join(RUN, f"app-{self.name}.ctl"),
            "--peer-pulse", f"unix:{PEER}/pulse-native", "--sink", f"gm-to-human-{self.name}"])

    def open(self, files):
        """Open files in the running app: run its command again, behind the same keeper and routers.
        Single-instance apps (LibreOffice, GIMP...) hand the files to the running instance."""
        if self.x11:
            return {"ok": False, "error": f"{self.name} runs in its own X server; it can't open files once running"}
        env = self.env()
        env["WAYLAND_DISPLAY"] = f"app-{self.name}"
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/tmp/dbus-gm-route-{self.name}"
        if os.path.exists(f"/tmp/dbus-gm-a11y-{self.name}"):
            env["AT_SPI_BUS_ADDRESS"] = f"unix:path=/tmp/dbus-gm-a11y-{self.name}"
        argv = self.argv(files, first=False)
        with logfile(f"app-{self.name}") as out:
            p = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        threading.Thread(target=p.wait, daemon=True).start()
        log(f"{self.name}: open {files} (pid {p.pid})")
        return {"ok": True, "started": False, "opened": files}


def serve(apps):
    path = os.path.join(RUN, "gm-pair.sock")
    if os.path.exists(path):
        os.unlink(path)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    os.chmod(path, 0o600)
    srv.listen(16)
    log(f"starter on {path}")

    def handle(c):
        try:
            c.settimeout(10)
            buf = b""
            while not buf.endswith(b"\n"):
                d = c.recv(65536)
                if not d:
                    break
                buf += d
            req = json.loads(buf or b"{}")
            if req.get("op") == "status":
                reply = {"ok": True, "apps": {n: {"running": a.running(), "pid": a.pid} for n, a in apps.items()}}
            elif req.get("op") == "start" and req.get("app") in apps:
                reply = apps[req["app"]].start([str(f) for f in req.get("files") or []])
            else:
                reply = {"ok": False, "error": f"unknown request {req}"}
        except Exception as e:
            reply = {"ok": False, "error": repr(e)}
        try:
            c.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass
        c.close()

    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


def a11y_address(timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = subprocess.run(["gdbus", "call", "--session", "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus",
                            "--method", "org.a11y.Bus.GetAddress"], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip().startswith("('"):
            return r.stdout.strip()[2:-3]
        time.sleep(1)
    return None


def agent(conf):
    apps = {c["name"]: SharedApp(c) for c in conf.get("apps", [])}
    # its process tree: gm-shared-app NAME (the image's link), or gm-shared-app.py NAME (run from the source)
    rules = [f"--app-tree={a.flag}=*gm-shared-app{ext} {n} *" for n, a in apps.items() for ext in ("", ".py")]
    Helper("gate-session", tool("gm-dbus-gate") + ["--listen", os.path.join(RUN, "gate-session.sock"),
                                                   "--bus", os.environ["DBUS_SESSION_BUS_ADDRESS"], *rules])
    a11y = a11y_address()
    if a11y:
        Helper("gate-a11y", tool("gm-dbus-gate") + ["--listen", os.path.join(RUN, "gate-a11y.sock"), "--bus", a11y, *rules])
    else:
        log("no AT-SPI bus: no gate-a11y.sock")
    uno = [a for a in apps.values() if a.uno]
    if uno:
        if len(uno) > 1:
            log(f"only one UNO app is gated; using {uno[0].name}")
        Helper("uno-gate", tool("gm-uno-gate") + ["--listen", os.path.join(RUN, "gate-uno.sock"),
                                                  "--target", UNO_PIPE, "--flag", uno[0].flag])
    Helper("lock-ui", tool("gm-lock-ui") + ["--as", "agent"])
    threading.Thread(target=serve, args=(apps,), daemon=True).start()
    for a in apps.values():
        if a.autostart and not a.running():
            a.start([])


def human(conf):
    Helper("relay", tool("gm-dbus-route") + ["--relay", "--listen", os.path.join(RUN, "bus-relay"),
                                             "--bus", os.environ["DBUS_SESSION_BUS_ADDRESS"]])
    sock = os.path.join(RUN, "pulse-native")
    for _ in range(60):
        r = subprocess.run(["pactl", "list", "modules", "short"], capture_output=True, text=True)
        if r.returncode == 0:
            if f"socket={sock}" not in r.stdout:
                r = subprocess.run(["pactl", "load-module", "module-native-protocol-unix", f"socket={sock}",
                                    "auth-anonymous=1"], capture_output=True, text=True)
                log(f"PulseAudio at {sock}: {r.returncode} {r.stdout.strip()} {r.stderr.strip()}")
            break
        time.sleep(1)
    else:
        log("PulseAudio never came up: the apps' sound stays on the agent's desktop")
    Helper("lock-ui", tool("gm-lock-ui") + ["--as", "human"])


def main():
    role = os.environ.get("GM_ROLE")
    try:
        with open(CONF) as f:
            conf = json.load(f)
    except (OSError, ValueError) as e:
        log(f"no pair config ({e}); nothing to do")
        return
    if role not in ("agent", "human"):
        log(f"GM_ROLE={role!r}: not part of a pair; nothing to do")
        return
    log(f"pair {conf.get('name')}: the {role}'s desktop; apps {[a['name'] for a in conf.get('apps', [])]}")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    (agent if role == "agent" else human)(conf)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
