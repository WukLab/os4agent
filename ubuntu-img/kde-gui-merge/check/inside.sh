#!/bin/bash
# Runs INSIDE the container as user abc (podman exec -u abc ... /check/inside.sh).
# Launches each app into the live Plasma session, screenshots it, and
# records whether the app is a native Wayland client (connected to
# KWin's wayland-0) or an X11 client (connected to Xwayland :1).
set -u
OUT=/check/out
mkdir -p $OUT
log() { echo "[inside $(date +%T)] $*" | tee -a $OUT/inside.log; }

# Import the session environment from plasmashell (dbus-run-session makes the bus address).
PS=$(pgrep -u abc -x plasmashell | head -1)
[ -n "$PS" ] || { log "plasmashell not running"; exit 1; }
while IFS= read -r -d '' kv; do
    case "$kv" in
        DBUS_SESSION_BUS_ADDRESS=*|WAYLAND_DISPLAY=*|XDG_RUNTIME_DIR=*|DISPLAY=*|QT_QPA_PLATFORM=*|\
        XDG_CURRENT_DESKTOP=*|XDG_SESSION_TYPE=*|KDE_*|QT_WAYLAND_RECONNECT=*|SAL_USE_VCLPLUGIN=*|\
        MOZ_ENABLE_WAYLAND=*|XCURSOR_*|XDG_CONFIG_DIRS=*|XDG_DATA_DIRS=*|PIXELFLUX_WAYLAND=*|\
        LANG=*|HOME=*|PATH=*|UV_USE_IO_URING=*) export "$kv" ;;
    esac
done < /proc/$PS/environ
log "session: WAYLAND_DISPLAY=$WAYLAND_DISPLAY DISPLAY=$DISPLAY QT_QPA_PLATFORM=${QT_QPA_PLATFORM:-} QT_WAYLAND_RECONNECT=${QT_WAYLAND_RECONNECT:-} SAL_USE_VCLPLUGIN=${SAL_USE_VCLPLUGIN:-}"

# Which display server is each process of an app connected to? (needs ss from iproute2)
classify() { # $1 = pgrep -f pattern
    local pids; pids=$(pgrep -u abc -f "$1" | tr '\n' ' ')
    python3 - "$XDG_RUNTIME_DIR/wayland-0" "/tmp/.X11-unix/X1" $pids <<'EOF'
import os, re, subprocess, sys
wl, x11, pids = sys.argv[1], sys.argv[2], sys.argv[3:]
rows = subprocess.run(["ss", "-xpn"], capture_output=True, text=True).stdout.splitlines()
# server-side rows: local path = wl/x11 socket, peer inode = client's socket inode
server_peer = {}
for r in rows:
    f = r.split()
    if len(f) >= 8 and (f[4] in (wl, x11) or f[4].startswith("@" + x11)):
        server_peer[f[7]] = "wayland-0" if f[4] == wl else "X11 :1"
res = {}
for pid in pids:
    try:
        inodes = {re.search(r"socket:\[(\d+)\]", os.readlink(f"/proc/{pid}/fd/{fd}")).group(1)
                  for fd in os.listdir(f"/proc/{pid}/fd")
                  if os.readlink(f"/proc/{pid}/fd/{fd}").startswith("socket:")}
    except Exception:
        continue
    kinds = sorted({server_peer[i] for i in inodes if i in server_peer})
    if kinds:
        comm = open(f"/proc/{pid}/comm").read().strip()
        res.setdefault(", ".join(kinds), []).append(f"{comm}({pid})")
print("; ".join(f"{k}: {' '.join(v)}" for k, v in res.items()) or "no display connection found")
EOF
}

shot() { timeout 30 desktop-screenshot "$OUT/$1.png" >/dev/null 2>>$OUT/screenshot-errors.log; [ -f "$OUT/$1.png" ] && log "screenshot $1.png" || log "screenshot $1 FAILED"; }

shot 00-desktop
launch() { # $1 = name, $2 = pgrep pattern, $3 = wait seconds, rest = command
    local name=$1 pat=$2 wait=$3; shift 3
    log "launch $name: $*"
    setsid "$@" > $OUT/$name.log 2>&1 < /dev/null &
    sleep "$wait"
    log "$name processes: $(pgrep -u abc -f "$pat" | wc -l); display: $(classify "$pat")"
    shot "$name"
}
launch writer  'soffice.bin'          12 libreoffice --writer --norestore
launch calc    'soffice.bin'           6 libreoffice --calc --norestore
launch impress 'soffice.bin'           6 libreoffice --impress --norestore
launch gimp    'gimp'                 25 gimp --no-splash
launch code    '/usr/share/code/code' 15 /usr/local/bin/wrapped-code --new-window
launch thunderbird 'thunderbird'      15 /usr/local/bin/wrapped-thunderbird
launch chromium '/usr/lib/chromium'   10 /usr/local/bin/wrapped-chromium --new-window about:blank

log "env of LibreOffice: $(tr '\0' '\n' < /proc/$(pgrep -u abc -x soffice.bin | head -1)/environ | grep -E '^(QT_WAYLAND_RECONNECT|SAL_USE_VCLPLUGIN|QT_QPA_PLATFORM)=' | tr '\n' ' ')"
log "done"
