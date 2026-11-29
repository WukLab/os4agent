#!/usr/bin/env python3
"""gm-pair-launch: the launcher (menu entry, desktop icon, "open with") of a shared app.

  gm-pair-launch [--launcher ID] APP [FILE|URL...]

On both desktops of a pair, gm-pair-setup points the launchers of every
shared app at this (Exec=gm-pair-launch --launcher ID APP %U).

The agent's desktop (GM_ROLE=agent): asks gm-pair-session to start APP, or
to open the files in it. If the human holds APP, it says so instead (a
notification), and nothing is opened.

The human's desktop (GM_ROLE=human): takes APP from the agent (gm-lockd
acquire). gm-lockd moves the running app here, or has it started first if
it isn't running. The files are opened in it. Only files in ~/Documents
can be: the app runs on the agent's desktop, and that is the folder synced
between the two (at every hand-off, before the files are opened).

If gm-lockd (or gm-pair-session) can't be reached, or doesn't manage APP,
it starts the launcher's own program (the Exec of ID's system .desktop
file) as on any desktop.
"""
import json
import os
import shlex
import socket
import subprocess
import sys
from urllib.parse import unquote, urlparse

RUN = os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG")
LOCK = os.environ.get("GM_LOCK_SOCKET", "/gm-lock/lockd.sock")
CONF = os.environ.get("GM_PAIR_CONF", "/etc/gm/pair/pair.json")


def request(path, req, timeout=180):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(path)
    s.sendall((json.dumps(req) + "\n").encode())
    buf = b""
    while not buf.endswith(b"\n"):
        d = s.recv(65536)
        if not d:
            break
        buf += d
    s.close()
    return json.loads(buf)


def notify(title, body):
    subprocess.run(["notify-send", "-a", "gui-merge", "-i", "emblem-shared", title, body],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def fallback(launcher, files):
    """Run ID's own Exec, field codes expanded, as a desktop would."""
    path = f"/usr/share/applications/{launcher}.desktop" if launcher else None
    line, section = None, None
    try:
        with open(path) as f:
            for raw in f:
                raw = raw.strip()
                if raw.startswith("["):
                    section = raw
                elif section == "[Desktop Entry]" and raw.startswith("Exec="):
                    line = raw[5:]
                    break
    except (OSError, TypeError):
        pass
    if not line:
        sys.exit(f"gm-pair-launch: nothing to start (no shared app, no launcher {launcher!r})")
    argv = []
    for tok in shlex.split(line):
        if tok in ("%U", "%F"):
            argv += files
        elif tok in ("%u", "%f"):
            argv += files[:1]
        elif tok.startswith("%") and len(tok) == 2:
            continue
        else:
            argv.append(tok.replace("%%", "%"))
    os.execvp(argv[0], argv)


def local_path(arg):
    if arg.startswith("file://"):
        return unquote(urlparse(arg).path)
    if "://" in arg:
        return None                   # a URL: passed on as it is
    return os.path.abspath(arg)


def main():
    args = sys.argv[1:]
    launcher = None
    if args[:1] == ["--launcher"]:
        launcher, args = args[1], args[2:]
    if not args:
        sys.exit(__doc__.strip())
    app, files = args[0], args[1:]
    role = os.environ.get("GM_ROLE")
    try:
        with open(CONF) as f:
            conf = json.load(f)
    except (OSError, ValueError):
        conf = {}

    try:
        st = request(LOCK, {"op": "status"}, timeout=5).get("apps", {}).get(app)
    except (OSError, ValueError):
        st = None

    if role == "agent":
        if st and st.get("owner") == "human":
            notify(f"{app} is with the human", "It comes back to you when they give it back.")
            print(json.dumps({"ok": False, "app": app, "held_by": "human"}))
            sys.exit(3)
        try:
            r = request(os.path.join(RUN, "gm-pair.sock"), {"op": "start", "app": app, "files": files})
        except (OSError, ValueError):
            fallback(launcher, files)
        print(json.dumps({"app": app, **r}))
        sys.exit(0 if r.get("ok") else 1)

    if st is None:                    # no pair, or not a shared app: a plain launcher
        fallback(launcher, files)
    docs = os.path.realpath((conf.get("documents") or {}).get("dir", os.path.expanduser("~/Documents")))
    sync = (conf.get("documents") or {}).get("sync", True)
    keep, dropped = [], []
    for f in files:
        p = local_path(f)
        if p is None:
            keep.append(f)
        elif sync and (os.path.realpath(p) + "/").startswith(docs + "/"):
            keep.append(os.path.realpath(p))
        else:
            dropped.append(p)
    if dropped:
        notify(f"Not opened in {app}",
               f"{app} runs on the agent's desktop, which only shares ~/Documents with yours: "
               + ", ".join(os.path.basename(p) for p in dropped))
    r = request(LOCK, {"op": "acquire", "app": app, "who": "human", "files": keep})
    print(json.dumps({"shared": True, "app": app, **r, **({"not_opened": dropped} if dropped else {})}))
    if not r.get("ok"):
        notify(f"Couldn't take {app}", r.get("error") or r.get("start_error") or json.dumps(r))
    elif r.get("start_error"):
        notify(f"{app} didn't start", r["start_error"])
    sys.exit(0 if r.get("ok") else 3)


if __name__ == "__main__":
    main()
