#!/bin/bash
# Selkies' compositor (wayland-1) going away and coming back: KWin, which is
# nested in it, dies with it. Does the session (plasmashell, session bus) and
# a running Qt app survive?
#   outage 0  : kill -9 selkies (s6 restarts it at once)
#   outage N  : s6-svc -d svc-selkies for N seconds, then -u
# Results: check/out-selkies/ (log + screenshots)
set -u
cd "$(dirname "$0")"
C=gm-selkies-test
IMG=${IMG:-localhost/gui-merge-webtop:kde}
OUT=out-selkies
podman unshare rm -rf $OUT; mkdir -p $OUT; chmod 777 $OUT
log() { echo "[selkies-outage $(date +%T)] $*" | tee -a $OUT/run.log; }
podman rm -f $C > /dev/null 2>&1
podman run -d --name $C --shm-size=1g -e SELKIES_MANUAL_WIDTH=1280 -e SELKIES_MANUAL_HEIGHT=800 \
    -v "$PWD/$OUT":/out:z "$IMG" > /dev/null || exit 1
for _ in $(seq 120); do podman exec $C pgrep -x plasmashell > /dev/null 2>&1 && break; sleep 1; done
sleep 10
SESSION='while IFS= read -r -d "" kv; do case "$kv" in DBUS_SESSION_BUS_ADDRESS=*|XDG_RUNTIME_DIR=*|PATH=*|HOME=*) export "$kv";; esac; done < /proc/$(pgrep -u abc -x plasmashell | head -1)/environ;'
in_() { podman exec -u abc $C bash -c "$SESSION $*"; }
typ() { in_ "kwin-activate 'LibreOffice Writer' > /dev/null && python3 -c 'import pyautogui as p; p.hotkey(\"ctrl\", \"end\"); p.write(\"$1\")'"; }

in_ "gm-run -- soffice --writer --norestore" > /dev/null
for _ in $(seq 60); do in_ kwin-windows 2>/dev/null | grep -q "LibreOffice Writer" && break; sleep 1; done
sleep 2
typ "Before any outage. "
LO=$(podman exec $C pgrep -x soffice.bin)
BUS=$(in_ 'echo $DBUS_SESSION_BUS_ADDRESS')
log "LibreOffice pid $LO, session bus $BUS"

for outage in 0 10 30; do
    if [ "$outage" = 0 ]; then
        log "=== outage 0: kill -9 selkies"; podman exec $C pkill -9 -x selkies
    else
        log "=== outage ${outage}s: selkies down"; podman exec $C s6-svc -d /run/service/svc-selkies
        sleep "$outage"; podman exec $C s6-svc -u /run/service/svc-selkies; log "selkies up again"
    fi
    for _ in $(seq 60); do in_ kwin-windows 2>/dev/null | grep -q "LibreOffice Writer" && break; sleep 1; done
    sleep 3
    log "LibreOffice pid now $(podman exec $C pgrep -x soffice.bin | paste -sd,) (was $LO); session bus $( [ "$(in_ 'echo $DBUS_SESSION_BUS_ADDRESS')" = "$BUS" ] && echo unchanged || echo CHANGED)"
    log "windows: $(in_ kwin-windows 2>&1 | cut -f2 | paste -sd '|')"
    typ "After ${outage}s outage. "; sleep 1
    in_ "desktop-screenshot /out/after-${outage}s.png"
done
log "kwin-xwayland.log:"; podman exec $C cat /tmp/kwin-xwayland.log | sed 's/^/    /' | tee -a $OUT/run.log
log "gm-respawn (plasmashell):"; podman exec $C grep gm-respawn /tmp/gm-respawn-plasmashell.log | sed 's/^/    /' | tee -a $OUT/run.log
log "done (container $C left running)"
