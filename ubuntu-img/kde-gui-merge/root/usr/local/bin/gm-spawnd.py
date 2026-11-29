#!/usr/bin/env python3
"""gm-spawnd: spawn commands inside the desktop session's process tree.

Started from the Plasma session's autostart (/custom-cont-init.d/40-gm-spawnd).
It listens on $XDG_RUNTIME_DIR/gm-spawn.sock. Clients use `gm-run`.

Why. A process started with `podman exec` hangs off a separate conmon, outside
the container init's process tree. CRIU (tfork, `podman container clone --live`)
refuses to dump a container in which an in-tree process holds a pidfd to such a
process: "pidfd pid N is not a part of process tree". dbus-daemon 1.16 keeps a
pidfd for every connected client. So any long-lived app started via
`podman exec` that touches the session bus makes the container unclonable.
Processes spawned here are children of gm-spawnd: inside the tree, and in the
full session environment (session bus, WAYLAND_DISPLAY, ...).

Request (one JSON line per connection):
  {"argv": [...], "env": {...}, "stdout": PATH, "stderr": PATH, "cwd": PATH}
Reply: {"ok": true, "pid": N}
"""
import json
import os
import socket
import subprocess
import sys
import threading

SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG"), "gm-spawn.sock")


def handle(conn):
    try:
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
        req = json.loads(buf)
        env = dict(os.environ)
        env.update(req.get("env") or {})
        out = open(req.get("stdout") or os.devnull, "ab")
        err = open(req.get("stderr") or os.devnull, "ab")
        p = subprocess.Popen(req["argv"], env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                             cwd=req.get("cwd") or os.environ.get("HOME", "/"), start_new_session=True)
        out.close()
        err.close()
        threading.Thread(target=p.wait, daemon=True).start()  # reap it when it exits
        reply = {"ok": True, "pid": p.pid}
    except Exception as e:
        reply = {"ok": False, "error": repr(e)}
    conn.sendall((json.dumps(reply) + "\n").encode())
    conn.close()


def main():
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(SOCK)
    os.chmod(SOCK, 0o600)
    srv.listen(16)
    print(f"gm-spawnd: listening on {SOCK}", file=sys.stderr, flush=True)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
