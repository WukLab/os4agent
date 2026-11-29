#!/bin/bash
# Host-side smoke test for localhost/gui-merge-webtop:kde.
#   ./check/run-check.sh            start container, launch every app, screenshot
# Results: check/out/, next to this script (screenshots, inside.log, per-app logs)
set -u
cd "$(dirname "$0")"
NAME=gm-webtop-check
IMG=${IMG:-localhost/gui-merge-webtop:kde}
podman unshare rm -rf out && mkdir -p out && chmod 777 out   # abc (uid 911 in the container) writes here under rootless podman
podman rm -f $NAME >/dev/null 2>&1
podman run -d --name $NAME -p 13000:3000 -p 13001:3001 --shm-size=1g \
    -e SELKIES_MANUAL_WIDTH=1280 -e SELKIES_MANUAL_HEIGHT=800 \
    -v "$PWD":/check:z "$IMG" > /dev/null || exit 1
echo "waiting for plasmashell..."
for _ in $(seq 120); do
    podman exec $NAME pgrep -x plasmashell > /dev/null 2>&1 && break
    sleep 1
done
podman exec $NAME pgrep -x plasmashell > /dev/null || { echo "plasmashell never started"; podman logs $NAME | tail -40; exit 1; }
sleep 8
echo "== session processes"
podman exec $NAME ps -eo user,pid,comm --sort=pid | grep -E "kwin|Xwayland|plasmashell|selkies|pixelflux|dbus-daemon|pipewire" | tee out/processes.txt
podman exec -u abc $NAME bash /check/inside.sh
podman exec -u abc $NAME bash /check/inside-agent.sh
echo "container $NAME left running: https://localhost:13001  (podman rm -f $NAME to remove)"
