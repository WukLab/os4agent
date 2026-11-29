#!/usr/bin/env python3
"""gm-launch: start an app, or take over the shared instance if gm-lockd manages it.

  gm-launch [--as human|agent] APP -- COMMAND [ARGS...]

For a desktop's launchers (menu entries, .desktop Exec=): if gm-lockd
manages APP (one instance shared between the agent's and the human's
desktop), acquire it instead of starting a second copy. gm-lockd then moves
the running instance here. Otherwise (no coordinator, or an app it doesn't
manage), exec COMMAND as usual.

The lock socket comes from GM_LOCK_SOCKET (default /gm-lock/lockd.sock).
"""
import json
import os
import socket
import sys

SOCK = os.environ.get("GM_LOCK_SOCKET", "/gm-lock/lockd.sock")


def request(req):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(30)
    s.connect(SOCK)
    s.sendall((json.dumps(req) + "\n").encode())
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    s.close()
    return json.loads(buf)


def main():
    args = sys.argv[1:]
    who = "human"
    if args[:1] == ["--as"]:
        who, args = args[1], args[2:]
    if "--" not in args or args.index("--") != 1 or len(args) < 3:
        sys.exit(__doc__.strip())
    app, cmd = args[0], args[2:]
    try:
        apps = request({"op": "status"}).get("apps", {})
    except (OSError, ValueError):
        apps = {}
    if app in apps:
        r = request({"op": "acquire", "app": app, "who": who})
        print(json.dumps({"shared": True, "app": app, **r}))
        sys.exit(0 if r.get("ok") else 3)
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
