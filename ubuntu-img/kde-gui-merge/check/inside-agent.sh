#!/bin/bash
# Runs INSIDE the container as abc, after inside.sh has opened the apps.
#   1. agent tools: kwin-windows / kwin-activate, the pyautogui shim (kwin-input)
#   2. KWin crash recovery: SIGSEGV kwin_wayland, see who survives, type again
set -u
OUT=/check/out
log() { echo "[agent $(date +%T)] $*" | tee -a $OUT/inside-agent.log; }
shot() { timeout 30 desktop-screenshot "$OUT/$1.png" 2>>$OUT/screenshot-errors.log && log "screenshot $1.png"; }
import_env() {
    local ps; ps=$(pgrep -u abc -x plasmashell | head -1)
    while IFS= read -r -d '' kv; do
        case "$kv" in DBUS_SESSION_BUS_ADDRESS=*|WAYLAND_DISPLAY=*|XDG_RUNTIME_DIR=*|DISPLAY=*|PATH=*|HOME=*|LANG=*) export "$kv" ;; esac
    done < /proc/$ps/environ
}
import_env

# ---- 1. agent tools ----
log "kwin-windows: $(kwin-windows | cut -f2 | paste -sd '|')"
log "kwin-activate: $(kwin-activate 'LibreOffice Writer' | cut -f2)"
python3 - <<'EOF' 2>&1 | tee -a $OUT/inside-agent.log
import time, pyautogui as p
t = time.time()
p.hotkey("ctrl", "a"); p.press("delete")
p.write("Typed by the pyautogui shim. "); p.write("Grüße ✓ 你好 ")
p.hotkey("ctrl", "b"); p.write("bold"); p.hotkey("ctrl", "b"); p.write(" plain")
p.press("enter"); p.write("Second line.")
print(f"[agent] pyautogui: size={p.size()} typed in {time.time() - t:.2f}s (PAUSE={p.PAUSE})")
EOF
shot agent-1-typed
python3 -c 'import pyautogui as p; p.click(566, 43)'   # Writer's Help menu
shot agent-2-menu
python3 -c 'import pyautogui as p; p.press("esc")'

# ---- 2. KWin crash ----
declare -A PID
for a in kwin_wayland plasmashell kded6 soffice.bin Xwayland thunderbird chromium; do PID[$a]=$(pgrep -u abc -x $a | head -1); done
PID[gimp]=$(pgrep -u abc -f '^gimp' | head -1)
PID[code]=$(pgrep -u abc -f '^/usr/share/code/code' | head -1)
WL_INODE=$(stat -c %i $XDG_RUNTIME_DIR/wayland-0)
BUS_BEFORE=$DBUS_SESSION_BUS_ADDRESS
log "CRASH: kill -SEGV kwin_wayland (pid ${PID[kwin_wayland]})"
kill -SEGV ${PID[kwin_wayland]}
sleep 12
import_env
log "kwin_wayland now pid $(pgrep -u abc -x kwin_wayland | paste -sd ,); wayland-0 inode $WL_INODE -> $(stat -c %i $XDG_RUNTIME_DIR/wayland-0)"
log "session bus $( [ "$BUS_BEFORE" = "$DBUS_SESSION_BUS_ADDRESS" ] && echo unchanged || echo "CHANGED ($BUS_BEFORE -> $DBUS_SESSION_BUS_ADDRESS)")"
for a in $(echo "${!PID[@]}" | tr ' ' '\n' | sort); do
    [ "$a" = kwin_wayland ] && continue
    [ -z "${PID[$a]}" ] && { log "  $a: was not running"; continue; }
    if kill -0 ${PID[$a]} 2>/dev/null; then log "  $a (${PID[$a]}): survived"
    else log "  $a (${PID[$a]}): died; now: $(pgrep -u abc -x $a | paste -sd , || true)"; fi
done
for f in /tmp/gm-respawn-*.log; do [ -f "$f" ] && log "$(basename $f): $(grep -E 'gm-respawn|[Ee]rror|[Cc]rash|[Ff]atal|wayland' "$f" | tail -3 | paste -sd '|')"; done
shot crash-1-after
log "kwin-windows: $(kwin-windows | cut -f2 | paste -sd '|')"
log "kwin-activate: $(kwin-activate 'LibreOffice Writer' | cut -f2)"
python3 -c 'import pyautogui as p; p.hotkey("ctrl", "end"); p.press("enter"); p.write("Typed after KWin crashed and restarted.")'
shot crash-2-typed
log done
