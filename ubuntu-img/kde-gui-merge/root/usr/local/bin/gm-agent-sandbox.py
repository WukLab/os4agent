#!/usr/bin/env python3
"""gm-agent-sandbox: run one agent command where it sees only what the agent may use.

  gm-agent-sandbox [--net | --no-net] [--allow NAME]... -- COMMAND [ARGS...]

The agent's gates (gm-dbus-gate, the lock fence) only bind if the agent can't
go around them. Run every agent command through this wrapper, on the agent's
desktop, as the desktop user. It uses bubblewrap:

  /tmp              private: hides the session bus (/tmp/dbus-*), the shared
                    app's bus router socket, the X11 socket and LibreOffice's
                    private UNO pipe. gm-uno-gate's socket ($XDG_RUNTIME_DIR/
                    gate-uno.sock) appears there as the UNO pipe "gm-lo".
  $XDG_RUNTIME_DIR  replaced by one holding only
                      wayland-0           KWin (fake input for pyautogui, window queries)
                      wayland-1           Selkies' compositor (screenshots)
                      gate-session.sock   the agent's session-bus gate
                      gate-a11y.sock      the agent's AT-SPI gate
                      gm-agent-state/     the fence's observed epochs (GM_LOCK_EPOCH_DIR),
                                          kept across the agent's commands
                    and any --allow NAME. Gone: the real session and AT-SPI
                    buses, wl-keeper/wl-switch control sockets, the app
                    sockets, PulseAudio, the D-Bus relay.
  /peer             hidden (the human's desktop: its KWin, bus, sound)
  /gm-lock          only agent.sock, gm-lockd's agent socket (every request
                    there is the agent's; no freeze/thaw)
  /proc             its own pid namespace, so no /proc/PID/root into the
                    desktop's processes (needs the container started with
                    --security-opt unmask=/proc/*)

Environment: DBUS_SESSION_BUS_ADDRESS and AT_SPI_BUS_ADDRESS point at the
gates, GM_LOCK_SOCKET at the agent socket, WAYLAND_DISPLAY=wayland-0; DISPLAY
is unset.

The command is bracketed by gm-lockd's run/run_end, so it waits while a
desktop is being forked (gm-lock freeze); unless GM_AGENT_BRACKETED is set:
gui-merge's gm-agent-exec.py on the host already waited, before entering the container
(a podman exec'd process waiting inside would itself break the fork).
--no-net also unshares the network.
"""
import argparse
import json
import os
import socket
import subprocess
import sys

RUNTIME = os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG")
LOCKDIR = os.path.dirname(os.environ.get("GM_LOCK_SOCKET", "/gm-lock/lockd.sock"))
DEFAULT_ALLOW = ["wayland-0", "wayland-1", "gate-session.sock", "gate-a11y.sock"]


def lockd(req, path):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(180)                       # a run request waits while a fork is taken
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


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--allow", action="append", default=[], help="another runtime-dir entry to show")
    ap.add_argument("--no-net", action="store_true", help="also unshare the network")
    ap.add_argument("--net", action="store_true", help="(default) keep the network")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd:
        ap.error("COMMAND required")

    agent_sock = os.path.join(LOCKDIR, "agent.sock")
    state = os.path.join(RUNTIME, "gm-agent-state")        # the fence's observed epochs, across commands
    os.makedirs(state, mode=0o700, exist_ok=True)
    args = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/tmp", "--tmpfs", RUNTIME,
            "--unshare-pid", "--proc", "/proc", "--die-with-parent"]
    for name in DEFAULT_ALLOW + ["gm-agent-state"] + a.allow:
        p = os.path.join(RUNTIME, name)
        if os.path.exists(p):
            args += ["--bind", p, p]
    if os.path.isdir("/peer"):
        args += ["--tmpfs", "/peer"]
    if os.path.isdir(LOCKDIR) and os.path.realpath(LOCKDIR) != os.path.realpath(RUNTIME):
        args += ["--tmpfs", LOCKDIR]             # (in the runtime dir it is already hidden)
    if os.path.exists(agent_sock):
        args += ["--bind", agent_sock, agent_sock]
    uno = os.path.join(RUNTIME, "gate-uno.sock")
    if os.path.exists(uno):                  # LibreOffice's UNO, through gm-uno-gate, as the pipe "gm-lo"
        args += ["--bind", uno, f"/tmp/OSL_PIPE_{os.getuid()}_gm-lo"]
    if a.no_net:
        args += ["--unshare-net"]
    env = {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={RUNTIME}/gate-session.sock",
           "AT_SPI_BUS_ADDRESS": f"unix:path={RUNTIME}/gate-a11y.sock",
           "GM_LOCK_SOCKET": agent_sock, "GM_LOCK_EPOCH_DIR": state,
           "WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": RUNTIME}
    for k, v in env.items():
        args += ["--setenv", k, v]
    args += ["--unsetenv", "DISPLAY", "--", *cmd]

    token = None
    if os.path.exists(agent_sock) and not os.environ.get("GM_AGENT_BRACKETED"):   # gm-agent-exec did it
        try:
            token = lockd({"op": "run"}, agent_sock).get("token")    # waits while a fork is taken
        except (OSError, ValueError) as e:
            print(f"gm-agent-sandbox: gm-lockd: {e}", file=sys.stderr)
    try:
        rc = subprocess.run(args).returncode
    finally:
        if token is not None:
            try:
                lockd({"op": "run_end", "token": token}, agent_sock)
            except (OSError, ValueError):
                pass
    sys.exit(rc)


if __name__ == "__main__":
    main()
