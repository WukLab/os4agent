#!/usr/bin/env python3
"""gm-lock: client for gm-lockd, the gui-merge per-app lock coordinator.

  gm-lock status
  gm-lock acquire APP [--as human|agent] [--lease SECONDS]
  gm-lock release APP [--as human|agent]
  gm-lock observe APP     record the current epoch as "what the agent last saw"
                          (the pyautogui shim does this in screenshot())
  gm-lock freeze | thaw   hold all agent work while a desktop is forked (refused on the
                          agent's socket)

The socket comes from GM_LOCK_SOCKET (default /gm-lock/lockd.sock); --as
defaults to GM_LOCK_WHO, else agent. The exit status is 0 if the request
succeeded, 3 if the app is held by someone else, 1 otherwise.
The JSON reply is printed on stdout.
"""
import argparse
import json
import os
import socket
import sys

SOCK = os.environ.get("GM_LOCK_SOCKET", "/gm-lock/lockd.sock")


def request(req, sock=SOCK):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(30)
    s.connect(sock)
    s.sendall((json.dumps(req) + "\n").encode())
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    s.close()
    return json.loads(buf)


def epoch_file(app):
    d = os.environ.get("GM_LOCK_EPOCH_DIR", os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    return os.path.join(d, f"gm-lock-epoch-{app}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("op", choices=["status", "acquire", "release", "observe", "freeze", "thaw"])
    ap.add_argument("app", nargs="?")
    ap.add_argument("--as", dest="who", default=os.environ.get("GM_LOCK_WHO", "agent"))
    ap.add_argument("--lease", type=float)
    a = ap.parse_args()
    if a.op not in ("status", "freeze", "thaw") and not a.app:
        ap.error("APP required")
    if a.op == "observe":
        st = request({"op": "status"})["apps"][a.app]
        with open(epoch_file(a.app), "w") as f:
            f.write(str(st["epoch"]))
        reply = {"ok": True, "observed_epoch": st["epoch"], **st}
    elif a.op in ("freeze", "thaw"):
        reply = request({"op": a.op})
    else:
        req = {"op": a.op, "app": a.app, "who": a.who}
        if a.lease:
            req["lease"] = a.lease
        reply = request(req)
    print(json.dumps(reply))
    sys.exit(0 if reply.get("ok") else 3 if reply.get("held_by") else 1)


if __name__ == "__main__":
    main()
