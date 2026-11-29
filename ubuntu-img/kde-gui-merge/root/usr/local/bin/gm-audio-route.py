#!/usr/bin/env python3
"""gm-audio-route: a shared app's sound plays on the desktop of whoever holds it.

  gm-audio-route --flag FILE --keeper CTL --peer-pulse SERVER [--sink NAME]

Runs on the app's home desktop. The app's processes are the wl-keeper
sessions on CTL (its windows) and all their descendants. While FILE exists
(gm-lockd's hook creates it while the human holds the app), their playback
streams are moved to a tunnel sink that plays on the human's PulseAudio
(SERVER, e.g. unix:/peer/B-xdg/pulse-native); otherwise back to the home
default sink. Streams the app opens later follow too: the check runs twice
a second.

The human's PulseAudio must accept the connection: there, e.g.
  pactl load-module module-native-protocol-unix socket=/config/.XDG/pulse-native auth-anonymous=1
"""
import argparse
import json
import os
import socket
import subprocess
import time


def log(msg):
    print(f"[gm-audio-route {time.time():.3f}] {msg}", flush=True)


def pactl(*args):
    r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(f"pactl {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def keeper_pids(ctl):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(2)
    s.connect(ctl)
    s.sendall(b"status\n")
    out = b""
    while True:
        d = s.recv(65536)
        if not d:
            break
        out += d
    s.close()
    return {int(w[4:]) for line in out.decode().splitlines() for w in line.split() if w.startswith("pid=")}


def with_descendants(pids):
    children = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(d))
    out, todo = set(), list(pids)
    while todo:
        p = todo.pop()
        if p not in out:
            out.add(p)
            todo += children.get(p, [])
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flag", required=True)
    ap.add_argument("--keeper", required=True, help="the app's wl-keeper control socket")
    ap.add_argument("--peer-pulse", required=True)
    ap.add_argument("--sink", default="gm-to-human")
    a = ap.parse_args()
    log(f"app = sessions of {a.keeper} and their children; to {a.peer_pulse} while {a.flag} exists")
    last = None
    while True:
        try:
            routed = os.path.exists(a.flag)
            pids = with_descendants(keeper_pids(a.keeper))
            sinks = {s["name"]: s["index"] for s in json.loads(pactl("-f", "json", "list", "sinks"))}
            if routed and a.sink not in sinks:
                pactl("load-module", "module-tunnel-sink", f"server={a.peer_pulse}", f"sink_name={a.sink}")
                log(f"tunnel sink {a.sink} -> {a.peer_pulse} loaded")
                sinks = {s["name"]: s["index"] for s in json.loads(pactl("-f", "json", "list", "sinks"))}
            tunnel = sinks.get(a.sink)
            moved = []
            for si in json.loads(pactl("-f", "json", "list", "sink-inputs")):
                try:
                    pid = int(si.get("properties", {}).get("application.process.id", "0"))
                except ValueError:
                    continue
                if pid not in pids:
                    continue
                on_tunnel = si.get("sink") == tunnel
                if routed and not on_tunnel:
                    pactl("move-sink-input", str(si["index"]), a.sink)
                    moved.append((si["index"], pid, "human"))
                elif not routed and on_tunnel:
                    pactl("move-sink-input", str(si["index"]), "@DEFAULT_SINK@")
                    moved.append((si["index"], pid, "home"))
            for idx, pid, where in moved:
                log(f"stream #{idx} (pid {pid}) -> {where}")
            if routed != last:
                log(f"owner flag {'set' if routed else 'clear'}: app pids {sorted(pids)}")
                last = routed
        except Exception as e:  # noqa: BLE001 - keep running across keeper/pulse restarts
            log(f"{e!r}")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
