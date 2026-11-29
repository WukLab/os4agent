#!/usr/bin/env python3
"""gm-run [-e KEY=VALUE]... [-o STDOUT] [-E STDERR] -- CMD [ARGS...]

Start CMD inside the desktop session's process tree, through gm-spawnd. Use it
instead of `podman exec -d ... CMD` for anything long-lived. Otherwise the
container can't be tforked (see gm-spawnd). It prints the new pid. Run it as
the desktop user (abc).
"""
import argparse
import json
import os
import socket
import sys

SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG"), "gm-spawn.sock")


def main():
    ap = argparse.ArgumentParser(usage=__doc__)
    ap.add_argument("-e", dest="env", action="append", default=[])
    ap.add_argument("-o", dest="stdout")
    ap.add_argument("-E", dest="stderr")
    ap.add_argument("argv", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    argv = a.argv[1:] if a.argv[:1] == ["--"] else a.argv
    if not argv:
        ap.error("missing command")
    req = {"argv": argv, "env": dict(kv.split("=", 1) for kv in a.env),
           "stdout": a.stdout, "stderr": a.stderr, "cwd": os.getcwd()}
    s = socket.socket(socket.AF_UNIX)
    s.connect(SOCK)
    s.sendall((json.dumps(req) + "\n").encode())
    reply = json.loads(s.makefile().readline())
    if not reply.get("ok"):
        sys.exit(f"gm-run: {reply.get('error')}")
    print(reply["pid"])


if __name__ == "__main__":
    main()
