# gui-merge desktop image.
#
# Upstream linuxserver webtop, branch ubuntu-kde:
#   - Ubuntu 26.04
#   - Plasma 6.6 on KWin Wayland, nested in Selkies' pixelflux compositor
#     (PIXELFLUX_WAYLAND=true)
#   - Xwayland :1 for X11 apps
# On top of that: the task apps.
#
# Built FROM the published image so upstream stays untouched and easy to
# bump. Compare ../kde (Plasma 5 / X11 on Ubuntu 24.04), whose app recipes
# this reuses.

# ---- build stage: agent tools ----
# grim 1.5: Ubuntu 26.04 ships grim 1.4, which only speaks wlr-screencopy.
#   Selkies' compositor (wayland-1) offers ext-image-copy-capture-v1, which grim
#   supports from 1.5. See desktop-screenshot.
# kwin-input: xdotool replacement; injects pointer/keyboard input through
#   KWin's org_kde_kwin_fake_input. See src/kwin-input.c and the pyautogui shim.
# wl-switch: a per-app Wayland connection switch; see src/wl-switch.c. Built in, but
#   gui-merge's tools hand apps off with wl-keeper.
FROM docker.io/library/ubuntu:26.04 AS tools
RUN \
  apt-get update && \
  DEBIAN_FRONTEND=noninteractive \
  apt-get install --no-install-recommends -y \
    ca-certificates \
    gcc \
    git \
    libc6-dev \
    libjpeg-dev \
    libpixman-1-dev \
    libpng-dev \
    libwayland-bin \
    libwayland-dev \
    meson \
    ninja-build \
    pkg-config \
    plasma-wayland-protocols \
    wayland-protocols && \
  git clone --depth 1 -b v1.5.0 https://gitlab.freedesktop.org/emersion/grim.git /grim && \
  meson setup /grim/build /grim -Dman-pages=disabled && \
  ninja -C /grim/build
COPY src/kwin-input.c src/wl-switch.c /kwin-input/
RUN \
  cd /kwin-input && \
  gcc -O2 -Wall -Wextra -o wl-switch wl-switch.c && \
  P=/usr/share/plasma-wayland-protocols/fake-input.xml && \
  wayland-scanner client-header "$P" fake-input-client-protocol.h && \
  wayland-scanner private-code "$P" fake-input-protocol.c && \
  gcc -O2 -Wall -Wextra -Wno-unused-parameter -I. -o kwin-input kwin-input.c fake-input-protocol.c \
    $(pkg-config --cflags --libs wayland-client)

# ---- final image ----
FROM ghcr.io/linuxserver/webtop:ubuntu-kde

ARG DEBIAN_FRONTEND="noninteractive"

# QT_WAYLAND_RECONNECT=1
#   Qt >= 6.6 apps survive a dropped compositor connection by reconnecting to
#   $WAYLAND_DISPLAY. This is the basis of app hand-off; see
#   gui-merge's docs/HANDOFF.md (WukLab/merge4os). Plasma's startplasma-wayland would set it, but
#   upstream starts the session by hand (startwm_wayland.sh), so it is set
#   image-wide here.
# SAL_USE_VCLPLUGIN=kf6
#   LibreOffice on its KDE/Qt 6 backend: Wayland-native, reconnect-capable,
#   in-process KDE file dialogs.
# UV_USE_IO_URING=0
#   CRIU can't dump io_uring fds; keeps libuv (VS Code/Electron) on epoll.
ENV TITLE="gui-merge KDE" \
    QT_WAYLAND_RECONNECT=1 \
    SAL_USE_VCLPLUGIN=kf6 \
    UV_USE_IO_URING=0

RUN \
  echo "**** add microsoft repo for vscode ****" && \
  curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
    | gpg --dearmor -o /usr/share/keyrings/packages.microsoft.gpg && \
  echo "deb [arch=amd64 signed-by=/usr/share/keyrings/packages.microsoft.gpg] https://packages.microsoft.com/repos/code stable main" \
    > /etc/apt/sources.list.d/vscode.list && \
  echo "code code/add-microsoft-repo boolean false" | debconf-set-selections && \
  echo "**** add mozilla ppa for thunderbird (26.04 only ships a snap stub) ****" && \
  add-apt-repository -y ppa:mozillateam/ppa && \
  printf 'Package: *\nPin: release o=LP-PPA-mozillateam\nPin-Priority: 1001\n' \
    > /etc/apt/preferences.d/mozilla-ppa && \
  echo "**** install apps ****" && \
  apt-get update && \
  apt-get install --no-install-recommends -y \
    code \
    fonts-liberation \
    fonts-noto-cjk \
    fonts-noto-color-emoji \
    fonts-noto-core \
    gimp \
    gimp-data-extras \
    kde-spectacle \
    libreoffice-calc \
    libreoffice-impress \
    libreoffice-kf6 \
    libreoffice-style-breeze \
    libreoffice-writer \
    python3-uno \
    thunderbird && \
  echo "**** point launchers at the CRIU-friendly wrappers ****" && \
  for f in /usr/share/applications/com.microsoft.VSCode*.desktop \
           /usr/share/applications/code*.desktop; do \
    if [ -f "$f" ]; then \
      sed -i 's#^Exec=/usr/share/code/code#Exec=/usr/local/bin/wrapped-code#g' "$f"; \
    fi; \
  done && \
  sed -i \
    's#^Exec=thunderbird#Exec=/usr/local/bin/wrapped-thunderbird#g' \
    /usr/share/applications/thunderbird.desktop && \
  echo "**** no thunderbird autostart (first-run dialogs steal focus) ****" && \
  rm -f \
    /etc/xdg/autostart/thunderbird*.desktop \
    /etc/xdg/autostart/org.mozilla.thunderbird*.desktop && \
  echo "**** cleanup ****" && \
  apt-get autoclean && \
  rm -rf \
    /config/.cache \
    /config/.launchpadlib \
    /var/lib/apt/lists/* \
    /var/tmp/* \
    /tmp/*

# Screenshots.
# - desktop-screenshot (grim 1.5 on Selkies' compositor, wayland-1): works
#   without a GPU. It captures exactly what the web viewer sees.
# - kwin-screenshot and Spectacle use KWin's org.kde.KWin.ScreenShot2.
#   KWin 6.6 renders screenshots through EGL, so without a GPU (QPainter
#   compositing) every request is cancelled and Spectacle hangs.
# - KWIN_SCREENSHOT_NO_PERMISSION_CHECKS lets in-session tools call
#   ScreenShot2 when a GPU is passed in. KWin otherwise only allows
#   executables whose .desktop file declares X-KDE-DBUS-Restricted-Interfaces,
#   and KWIN_WAYLAND_NO_PERMISSION_CHECKS does not cover this interface.
ENV KWIN_SCREENSHOT_NO_PERMISSION_CHECKS=1
COPY --from=tools /grim/build/grim /usr/local/bin/grim
COPY --from=tools /kwin-input/kwin-input /kwin-input/wl-switch /usr/local/bin/
# Protocol XMLs for wl-keeper (/usr/local/bin/wl-keeper, from root/): it decodes every message
# between an app and the compositor with them. The -dev packages aren't installed in this stage.
COPY --from=tools /usr/share/wayland /usr/share/gm-wayland-protocols/wayland
COPY --from=tools /usr/share/wayland-protocols /usr/share/gm-wayland-protocols/wayland-protocols
COPY --from=tools /usr/share/plasma-wayland-protocols /usr/share/gm-wayland-protocols/plasma-wayland-protocols

# GIMP: no welcome/what's-new dialog, tips or update check on start (they steal focus).
#   GIMP shows the welcome dialog on the first run of each version, whatever
#   show-welcome-dialog says. It decides that from config-version, so pin it to
#   the installed version.
# Session: run plasmashell and kded6 through gm-respawn (restart on crash, as
#   systemd does in real Plasma). Upstream ends the whole session when
#   plasmashell exits, and both exit when KWin crashes.
# Session bus: also listening at /config/.XDG/bus (/etc/gm/session-bus.conf), its
#   first address, the same on every desktop: a shared app's routers moved with CRIU
#   (Path A) reconnect to the new desktop's bus there.
RUN \
  GIMP_VERSION=$(dpkg-query -W -f='${Version}' gimp | sed 's/-.*//') && \
  printf '%s\n' \
    '' \
    '# gui-merge: no first-run dialogs' \
    '(show-welcome-dialog no)' \
    '(show-tips no)' \
    '(check-updates no)' \
    "(config-version \"${GIMP_VERSION}\")" \
    >> /etc/gimp/3.0/gimprc && \
  sed -i \
    -e 's#^  kded6 &$#  gm-respawn kded6 kded6 \&#' \
    -e 's#^  plasmashell &$#  gm-respawn plasmashell plasmashell \&#' \
    -e 's#^dbus-run-session bash -c#dbus-run-session --config-file=/etc/gm/session-bus.conf bash -c#' \
    /defaults/startwm_wayland.sh && \
  grep -q '^  gm-respawn kded6 kded6 &$' /defaults/startwm_wayland.sh && \
  grep -q '^  gm-respawn plasmashell plasmashell &$' /defaults/startwm_wayland.sh && \
  grep -q '^dbus-run-session --config-file=/etc/gm/session-bus.conf' /defaults/startwm_wayland.sh

# add local files:
#   /kwin-xwayland.py          KWin launcher with socket handover (replaces upstream's)
#   /usr/local/bin/*           app wrappers, desktop-screenshot, kwin-screenshot,
#                              kwin-windows/kwin-activate, gm-respawn;
#                              hand-off: wl-keeper (windows), gm-dbus-route (notifications,
#                              portals, tray icons), gm-audio-route (sound), gm-launch (launchers),
#                              gm-lock-ui (give-back tray icon, notices), gm-shared-app (app + keeper
#                              + bus routers as one tree, for Path A), gm-x11-app (an X11 app in its
#                              own Xwayland); a pair (gui-merge's tools/gm-pair.py starts the container with GM_ROLE):
#                              gm-pair-setup (/custom-cont-init.d/50-gm-pair: launcher overrides),
#                              gm-pair-session (the desktop's half, from the session's autostart),
#                              gm-pair-launch (the shared apps' launchers);
#                              agent fencing: gm-lock, gm-dbus-gate, gm-uno-gate, gm-agent-sandbox
#                              (start the container with --security-opt unmask=/proc/* so the
#                              sandbox can have its own pid namespace);
#                              gm-spawnd/gm-run (/custom-cont-init.d/40-gm-spawnd: long-lived
#                              processes started inside the session's tree, as tfork needs)
#   /etc/gm/session-bus.conf   session bus config (also listens at /config/.XDG/bus)
#   pyautogui.py               Wayland pyautogui shim over kwin-input
#   LibreOffice .xcd, Thunderbird prefs, /custom-cont-init.d/*: first-run suppression, desktop icons
COPY /root /
# The Python commands are NAME.py in root/usr/local/bin; each is also NAME, the command run.
RUN cd /usr/local/bin && for f in *.py; do [ -e "${f%.py}" ] || ln -s "$f" "${f%.py}"; done

# No root for the desktop's user. gui-merge's fork merge runs CRIU from a desktop's /tmp/gfm with
# the host's privileges and restores the images there, so root inside a desktop is a way out of it
# (gui-merge's docs/FORK_MERGE.md §11), and the agent works as abc in its fork, and apps moved from the fork run
# as abc in the human's desktop. The base image gives abc sudo without a password (%sudo NOPASSWD),
# and abc's password is "abc", so both go:
#   DISABLE_SUDO=true   the base image's own switch: at every start sudo is made unusable and its
#                       NOPASSWD rule corrupted (without it, the start restores the rule);
#   abc out of sudo     so polkit doesn't take abc for an administrator: pkexec would want root's
#                       password, and root's is locked; su as well.
# abc keeps its password, which then gives nothing beyond abc. gui-merge's tools/gm-fork-merge.py
# refuses a desktop whose user can still become root through sudo.
ENV DISABLE_SUDO=true
RUN gpasswd -d abc sudo && ! id -nG abc | tr ' ' '\n' | grep -qx sudo
