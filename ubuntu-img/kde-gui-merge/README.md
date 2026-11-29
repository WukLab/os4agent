# gui-merge-webtop:kde

The desktop image of gui-merge (WukLab/merge4os, `gui-merge/`): a human's and an agent's desktops
sharing apps, and forks of a desktop merged back. gui-merge's host tools, tests and docs are there;
this folder is the image.

It is upstream
[linuxserver/docker-webtop `ubuntu-kde`](https://github.com/linuxserver/docker-webtop/tree/ubuntu-kde)
plus the task apps and gui-merge's pieces, built `FROM ghcr.io/linuxserver/webtop:ubuntu-kde` so
upstream stays untouched. It isn't derived from `../kde` (Ubuntu 24.04, Plasma 5.27).

| | |
|---|---|
| Base | Ubuntu 26.04.1, Plasma/KWin 6.6.6 (Wayland), Qt 6.10.2, libwayland 1.24, dbus 1.16.2, PipeWire |
| Display stack | Selkies' pixelflux compositor on `wayland-1` (what the browser streams) → KWin nested inside it, giving apps `wayland-0` and Xwayland `:1` |
| Apps | LibreOffice 26.2 Writer/Calc/Impress (`kf6` backend) with `python3-uno`, VS Code 1.147 (Microsoft's build, under its licence; the rest is open source), Thunderbird 140 ESR (Mozilla PPA, not the snap stub), GIMP 3.2.2, Chromium (upstream), Konsole, KWrite, Dolphin |
| Size | 7.1 GB (upstream 5.0 GB) |
| Agent tools | `pyautogui` shim, `kwin-input`, `kwin-windows`/`kwin-activate`, `desktop-screenshot`; see below |
| gui-merge's pieces | `wl-keeper`, `gm-shared-app`, the D-Bus and AT-SPI routers and gates, `gm-lock`, the pair's session pieces, `gm-spawnd`/`gm-run`; see below |

The Python commands are `NAME.py` in `root/usr/local/bin`; the Dockerfile links each to `NAME`
(after `COPY /root /`), the name it is run by.

## Use

```bash
podman build -t localhost/gui-merge-webtop:kde .
podman run -d --name gm-webtop -p 13000:3000 -p 13001:3001 --shm-size=1g localhost/gui-merge-webtop:kde
# browser: https://<host>:13001   (http on 13000)
podman exec -u abc gm-webtop desktop-screenshot /tmp/shot.png
```

Two desktops of this image sharing apps between an agent and a human: gui-merge's
`tools/gm-pair.py up` (`gui-merge/tools/README.md`). It starts the containers with
`GM_ROLE=agent|human` and the pair's config at `/etc/gm/pair/pair.json`; without them the image is
a plain desktop.

For tfork, which runs under root podman, copy the image to root's storage:
`podman save localhost/gui-merge-webtop:kde | sudo podman load`.

The build takes the current `ghcr.io/linuxserver/webtop:ubuntu-kde`: when upstream has moved, every
layer rebuilds (about 20 min, against 4–6 min from the cache).

The desktop's user `abc` is uid 911 (upstream's default `PUID`), not 1000: a host folder mounted
into a desktop must belong to it.

## Differences from upstream

- **`QT_WAYLAND_RECONNECT=1`, image-wide.** Qt apps (LibreOffice, KDE apps) reconnect when their
  compositor connection drops, which hand-off relies on. Plasma's own `startplasma-wayland` sets
  it, but upstream starts the session by hand.
- **`SAL_USE_VCLPLUGIN=kf6`.** LibreOffice runs as a Qt 6/KDE Wayland client.
- **CRIU-friendly launchers, as in `../kde`:**
  - `UV_USE_IO_URING=0` plus `wrapped-code` (no io_uring);
  - `wrapped-thunderbird` (no Mozilla sandboxes);
  - VS Code runs native Wayland (`--ozone-platform=wayland`), the same as upstream's Chromium
    wrapper.
- **No Thunderbird autostart.**
- **Desktop launchers** are seeded into `/config/Desktop`.
- **First-run screens suppressed** (checked on a fresh profile):
  - **LibreOffice:** a system-wide config layer
    `/usr/lib/libreoffice/share/registry/gui-merge.xcd` (`FirstRun`, `ShowTipOfTheDay`,
    `ooSetupLastVersion`).
  - **Thunderbird:** `defaults/pref/gui-merge.js` (no account setup, start page, rights, donation
    or update UI).
  - **GIMP:** `/etc/gimp/3.0/gimprc`. `show-welcome-dialog no` alone is not enough: GIMP shows the
    welcome window on the first run of every version, so `config-version` is pinned to the
    installed version.
  - **VS Code:** it has no system-wide settings, so `settings.json` is seeded at container start
    (`/custom-cont-init.d/20-seed-app-config`) with
    `workbench.welcomePage.experimentalOnboarding: false`, which gates the sign-in onboarding, plus
    `chat.disableAIFeatures`, `startupEditor: none`, and no updates, telemetry or tips.
- **No root for `abc`.** Upstream gives `abc` sudo without a password (`%sudo NOPASSWD`), and its
  password is `abc`. This image sets upstream's `DISABLE_SUDO=true` (at every start, sudo is made
  unusable and that rule corrupted) and takes `abc` out of the `sudo` group (so polkit doesn't
  treat it as an administrator, and `pkexec` would want root's password, which is locked). Why:
  gui-merge's `tools/gm-fork-merge.py` runs CRIU from a desktop with the host's privileges, and the
  agent works as `abc`; it refuses a desktop whose user can still become root. Use `podman exec`
  (as root) for root in a desktop.
- **Agent tools (Wayland replacements for the X11 bench tools):**

  | Tool | Replaces | How |
  |---|---|---|
  | `pyautogui` (system site-packages; `/lsiopy` sees it too) | the xdotool shim | Same API as `../kde`'s shim, driving `kwin-input`. `PAUSE = 0.1` s after each call, like real pyautogui: LibreOffice runs shortcuts asynchronously, so `hotkey('ctrl','b'); write(...)` races without it. With `GM_LOCK_APP` set, every input call is fenced by the app's lock (`begin`/`end` with the observed epoch), and raises `pyautogui.LockHeld` instead of acting while the human holds the app. |
  | `kwin-input` (C, built in the tools stage) | xdotool | KWin's `org_kde_kwin_fake_input` v6: absolute/relative pointer, buttons, scroll, keycodes. Text goes as keysyms, so it is layout-independent and handles Unicode. |
  | `kwin-windows [Q]`, `kwin-activate Q` | `wmctrl -l`, `xdotool windowactivate` | KWin's `/WindowsRunner` D-Bus interface (Match/Run). Needed because KWin's focus-stealing prevention leaves shell-launched windows in the background. |
  | `desktop-screenshot OUT.png` | scrot | grim 1.5 (built in the tools stage) on Selkies' compositor (`ext-image-copy-capture-v1`). Captures what the viewer sees; works with no GPU and no browser connected. |
  | `kwin-screenshot OUT.png [--window]` | | KWin's ScreenShot2. It needs EGL: without a GPU every request is cancelled (Spectacle hangs the same way). `KWIN_SCREENSHOT_NO_PERMISSION_CHECKS=1` is set for when a GPU is passed in (untested). |

- **KWin crash recovery.**
  - `/kwin-xwayland.py` replaces upstream's. Like `kwin_wayland_wrapper`, it owns `wayland-0` and
    the Xwayland socket, passes them to `kwin_wayland` (`--wayland-fd`, `--xwayland-fd`), and
    restarts KWin when it crashes.
  - `gm-respawn` restarts `plasmashell` and `kded6` the way systemd does in real Plasma.
    Upstream's session script is patched to start both through it, because `plasmashell` opts out
    of Qt reconnect and upstream ends the whole session when it exits.
  - After `kill -SEGV kwin_wayland`, KWin is back on the same socket inode and the session bus is
    unchanged; LibreOffice and `kded6` reconnect, `plasmashell` is respawned, and the LibreOffice
    document is intact and takes input. GTK, Electron, Mozilla and X11 apps die. Behind
    `wl-keeper`, an app survives it (gui-merge's `tests/keeper/run.sh` crashes KWin under a GTK
    app).
- **Selkies outage recovery.** KWin is nested in Selkies' compositor (`wayland-1`) and dies with
  it.
  - The launcher waits for `wayland-1` to accept connections again before restarting KWin.
    Meanwhile it keeps `wayland-0` open, so reconnecting Qt apps wait instead of failing.
  - `gm-respawn` backs off (1–10 s) and gives up only after 30 short-lived failures in a row.
  - `check/selkies-outage.sh` kills Selkies (`kill -9`, and held down for 10 s and 30 s): the same
    LibreOffice process survives each time, with an unchanged session bus, and its document takes
    typing after every outage.
- **LibreOffice taskbar icons after reconnect** come from KWin window rules
  (`/custom-cont-init.d/30-kwin-rules`). Qt re-creates windows with the app-wide
  `desktopFileName`, which LibreOffice only sets per window while creating it, so a reconnected
  Writer window would claim to be `libreoffice-startcenter`.

## gui-merge's pieces

See gui-merge's `docs/HANDOFF.md`, `docs/FORK_MERGE.md` and `tools/README.md`.

| Piece | What |
|---|---|
| `wl-keeper` | Keeps a Wayland app's connection alive and moves its windows between compositors (desktops). Holds the app's input (`hold`), optionally under an overlay with a label, and counts the input delivered to it. |
| `gm-shared-app` | Starts an app the way a shared app runs: one process tree with its wl-keeper and its session-bus and AT-SPI routers. First it removes a socket left at one of their paths that nothing listens on (`/proc/net/unix`; a killed run leaves them, and a fast-starting app would start against nobody and exit), and logs it. A live socket, or a file that isn't a socket, is left. |
| `gm-dbus-route` | An app's session-bus connection, with chosen services (notifications, portals, tray) on the desktop of whoever holds it. |
| `gm-dbus-gate` | D-Bus proxy for the agent's session and AT-SPI buses. While the human holds the app (a flag file written by gm-lockd's hook), method calls into the app get `AccessDenied`. |
| `gm-uno-gate` | The agent's way to LibreOffice's UNO, closed while the human holds it. |
| `gm-audio-route` | A shared app's sound plays on the desktop of whoever holds it. |
| `gm-lock` | Client for gui-merge's lock coordinator `tools/gm-lockd.py`, which runs on the host. |
| `gm-lock-ui` | What gm-lockd decided, visible on a desktop (the human's give-back tray icons). |
| `gm-pair-setup`, `gm-pair-session`, `gm-pair-launch` | A desktop's half of a pair: launchers rewired at container start (`/custom-cont-init.d/50-gm-pair`), the session's pieces, and the launcher that takes a shared app. |
| `gm-launch` | Starts an app, or takes over the shared instance if gm-lockd manages it. |
| `gm-agent-sandbox` | Runs one agent command where it sees only what the agent may use (start the container with `--security-opt unmask=/proc/*` so it can have its own pid namespace). |
| `gm-x11-app` | An X11 app inside its own rootful Xwayland, as one Wayland window. |
| `gm-spawnd` / `gm-run` | Start long-lived processes *inside* the session's process tree. tfork (CRIU) refuses a container where dbus-daemon holds a pidfd to a process `podman exec` started outside it. |
| `wl-switch` | A per-app Wayland connection switch (moves clients whose exe matches `-m`; control socket `to N`, `next`, `status`). Built in, not used by gui-merge's tools; `wl-keeper` does the hand-off. |

## Smoke test (`check/`)

`./check/run-check.sh`:
1. starts the container at 1280×800 (`SELKIES_MANUAL_WIDTH/HEIGHT`);
2. waits for plasmashell;
3. `check/inside.sh`: launches every app into the live session as `abc`, screenshots each one, and
   records which display server each app's processes are connected to (from `ss -xp` peer
   inodes);
4. `check/inside-agent.sh`: lists and activates windows, types and clicks through the pyautogui
   shim, then crashes KWin and records who survives and types again.

Output goes to `check/out/` (not kept in git). What it shows:

| App | Connected to | Reconnects by itself |
|---|---|---|
| LibreOffice Writer / Calc / Impress | `wayland-0` (one `soffice.bin`, `kf6`, `QT_WAYLAND_RECONNECT=1` in its env) | yes (Qt 6) |
| GIMP 3.2 | `wayland-0` (GTK 3) | no |
| VS Code | `wayland-0` + an X11 connection to `:1` | no |
| Thunderbird | `wayland-0`: Mozilla's launcher sets `MOZ_ENABLE_WAYLAND=1`, overriding upstream's `0` | no |
| Chromium | `wayland-0` | no |

The apps that don't reconnect by themselves are handed off through `wl-keeper`. No first-run
screen appears.

## Not done

- **GPU rendering:** untested; KWin's own screenshots need EGL.
- **VLC isn't in the image** (OSWorld uses it). VLC 3 is a Qt 5 app, so it needs `vlc` and
  `qtwayland5` (the image has Qt 6's Wayland plugin only). With both added to a container, it runs
  behind the keeper with no protocol errors.
- **Thunderbird's first-run account setup** (when a profile turns it back on; the image's prefs
  suppress it) stays at "Loading...": natively, behind the keeper and on X11 alike, with only the
  main process running. It's this Thunderbird (140.17 ESR, the newest in the PPA), not the keeper.
  A newer build from Mozilla hasn't been tried.
