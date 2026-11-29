# gui-merge-webtop:kde

The desktop of gui-merge (WukLab/merge4os, `gui-merge/`): a human's and an agent's desktops
sharing apps, and forks merged back. Its tools and tests are there; this folder is the image.
It was `gui-merge/images/webtop-kde` until 2026-11-29. Its Python commands are `NAME.py` here; the
image links each to `NAME` (the Dockerfile, after `COPY /root /`).

Desktop image for the hand-off work. It is upstream
[linuxserver/docker-webtop `ubuntu-kde`](https://github.com/linuxserver/docker-webtop/tree/ubuntu-kde)
plus the task apps, built `FROM ghcr.io/linuxserver/webtop:ubuntu-kde` so
upstream stays untouched.

| | |
|---|---|
| Base | Ubuntu 26.04.1, Plasma/KWin 6.6.6 (Wayland), Qt 6.10.2, libwayland 1.24, dbus 1.16.2, PipeWire |
| Display stack | Selkies' pixelflux compositor on `wayland-1` (what the browser streams) → KWin nested inside it, giving apps `wayland-0` and Xwayland `:1` |
| Apps | LibreOffice 26.2 Writer/Calc/Impress (`kf6` backend) with `python3-uno` (for `gm-lo-merge` and the UNO tests), VS Code 1.147, Thunderbird 140 ESR (Mozilla PPA, not the snap stub), GIMP 3.2.2, Chromium (upstream) |
| Size | 7.1 GB (upstream 5.0 GB) |
| Agent tools | `pyautogui` shim, `kwin-input`, `kwin-windows`/`kwin-activate`, `desktop-screenshot`; see below |
| Hand-off pieces | `wl-switch`, `gm-lock` (client of gui-merge's `tools/gm-lockd.py`), `gm-dbus-gate`, `gm-spawnd`/`gm-run`; see below |

## Differences from upstream

- **`QT_WAYLAND_RECONNECT=1`, image-wide.** Qt apps (LibreOffice, KDE apps)
  reconnect when their compositor connection drops, which is what hand-off
  relies on. Plasma's own `startplasma-wayland` sets it, but upstream starts
  the session by hand, so it was missing.
- **`SAL_USE_VCLPLUGIN=kf6`.** LibreOffice runs as a Qt 6/KDE Wayland
  client.
- **CRIU-friendly launchers, as in `~/os4agent/ubuntu-img`:**
  - `UV_USE_IO_URING=0` plus `wrapped-code` (no io_uring);
  - `wrapped-thunderbird` (no Mozilla sandboxes);
  - VS Code runs native Wayland (`--ozone-platform=wayland`), the same as
    upstream's Chromium wrapper.
- **No Thunderbird autostart.**
- **Desktop launchers** are seeded into `/config/Desktop`.
- **First-run screens suppressed** (verified on a fresh profile):
  - **LibreOffice:** a system-wide config layer
    `/usr/lib/libreoffice/share/registry/gui-merge.xcd` (`FirstRun`,
    `ShowTipOfTheDay`, `ooSetupLastVersion`).
  - **Thunderbird:** `defaults/pref/gui-merge.js` (no account setup, start
    page, rights, donation or update UI).
  - **GIMP:** `/etc/gimp/3.0/gimprc`. `show-welcome-dialog no` alone is not
    enough: GIMP shows the welcome window on the first run of every version,
    so `config-version` is pinned to the installed version.
  - **VS Code:** it has no system-wide settings, so `settings.json` is seeded
    at container start (`/custom-cont-init.d/20-seed-app-config`) with
    `workbench.welcomePage.experimentalOnboarding: false`, which gates the 2026
    sign-in onboarding, plus `chat.disableAIFeatures`, `startupEditor: none`,
    and no updates, telemetry or tips.
- **Agent tools (Wayland replacements for the X11 bench tools):**

  | Tool | Replaces | How |
  |---|---|---|
  | `pyautogui` (system site-packages; `/lsiopy` sees it too) | the xdotool shim | Same API as `~/os4agent/ubuntu-img`'s shim, driving `kwin-input`. `PAUSE = 0.1` s after each call, like real pyautogui: LibreOffice runs shortcuts asynchronously, so `hotkey('ctrl','b'); write(...)` raced without it. |
  | `kwin-input` (C, built in the tools stage) | xdotool | KWin's `org_kde_kwin_fake_input` v6: absolute/relative pointer, buttons, scroll, keycodes. Text goes as keysyms, so it is layout-independent and handles Unicode ("Grüße ✓ 你好" verified). |
  | `kwin-windows [Q]`, `kwin-activate Q` | `wmctrl -l`, `xdotool windowactivate` | KWin's `/WindowsRunner` D-Bus interface (Match/Run). Needed because KWin's focus-stealing prevention leaves shell-launched windows in the background. |
  | `desktop-screenshot OUT.png` | scrot | grim 1.5 (built in the tools stage) on Selkies' compositor (`ext-image-copy-capture-v1`). Captures what the viewer sees; works with no GPU and no browser connected. KWin's own ScreenShot2 / Spectacle need EGL: without a GPU every request is cancelled and Spectacle hangs. `KWIN_SCREENSHOT_NO_PERMISSION_CHECKS=1` is set for when a GPU is passed in (untested). |

- **KWin crash recovery.**
  - `/kwin-xwayland.py` replaces upstream's. Like `kwin_wayland_wrapper`, it
    owns `wayland-0` and the Xwayland socket, passes them to `kwin_wayland`
    (`--wayland-fd`, `--xwayland-fd`), and restarts KWin when it crashes.
  - `gm-respawn` restarts `plasmashell` and `kded6` the way systemd does in
    real Plasma. Upstream's session script is patched to start both through
    it, because `plasmashell` opts out of Qt reconnect and upstream ended the
    whole session when it exited.
  - Verified with `kill -SEGV kwin_wayland`:
    - KWin was back on the same socket inode and the session bus was
      unchanged.
    - LibreOffice and `kded6` reconnected; `plasmashell` was respawned.
    - The LibreOffice document was intact and accepted input.
    - GTK, Electron, Mozilla and X11 apps died, as expected.
- **Selkies outage recovery.** KWin is nested in Selkies' compositor
  (`wayland-1`) and dies with it.
  - The launcher waits for `wayland-1` to accept connections again before
    restarting KWin. Meanwhile it keeps `wayland-0` open, so reconnecting Qt
    apps wait instead of failing.
  - `gm-respawn` backs off (1–10 s) instead of giving up after a few
    failures.
  - Verified (`check/selkies-outage.sh`) with `kill -9 selkies` and with
    Selkies held down for 10 s and 30 s: the same LibreOffice process
    survived each time, with an unchanged session bus, and its document
    accepted typing after every outage. Before this fix, a 10 s outage ended
    the whole session.
- **LibreOffice taskbar icons after reconnect.** These come from KWin window
  rules (`/custom-cont-init.d/30-kwin-rules`). Qt re-creates windows with the
  app-wide `desktopFileName`, which LibreOffice only sets per window while
  creating it, so a reconnected Writer window claimed to be
  `libreoffice-startcenter`.
- **Hand-off pieces** (see gui-merge's `docs/`, `tests/`, `tools/`):

  | Piece | What |
  |---|---|
  | `wl-switch` | Per-app Wayland connection switch. Moves only clients whose exe matches `-m` (children stay put); control socket (`to N`, `next`, `status`). |
  | `gm-lock` | CLI for the lock coordinator `gui-merge/tools/gm-lockd.py`, which runs on the host. With `GM_LOCK_APP` set, the pyautogui shim fences every input call (`begin`/`end` with the observed epoch) and raises `pyautogui.LockHeld` instead of acting. |
  | `gm-dbus-gate` | D-Bus proxy for the agent's session and AT-SPI buses. While the human holds the app (a flag file written by gm-lockd's hook), method calls into the app get `AccessDenied`. |
  | `gm-spawnd` / `gm-run` | Start long-lived processes *inside* the session's process tree. tfork (CRIU) refuses a container where dbus-daemon holds a pidfd to a process `podman exec` started outside it. |
- **No root for `abc`** (2026-11-29). Upstream gives `abc` sudo without a password (`%sudo NOPASSWD`),
  and its password is `abc`. This image sets upstream's `DISABLE_SUDO=true` (at every start, sudo is
  made unusable and that rule corrupted) and takes `abc` out of the `sudo` group (so polkit doesn't
  treat it as an administrator, and `pkexec` would want root's password, which is locked). Why:
  gui-merge's `tools/gm-fork-merge.py` runs CRIU from a desktop with the host's privileges, and the agent works as
  `abc`; it refuses a desktop whose user can still become root. Use `podman exec` (as root) for root
  in a desktop. The image before this is tagged `localhost/gui-merge-webtop:kde-sudo`.

## Smoke test (`check/`)

`./check/run-check.sh` does the following:
1. Starts the container at 1280×800 (`SELKIES_MANUAL_WIDTH/HEIGHT`).
2. Waits for plasmashell.
3. `check/inside.sh`: launches every app into the live session as `abc`,
   screenshots each one, and records which display server each app's
   processes are connected to (from `ss -xp` peer inodes).
4. `check/inside-agent.sh`: lists and activates windows, types and clicks
   through the pyautogui shim, then crashes KWin and records who survives
   and types again.

Result (2026-11-19, `check/out/`):

| App | Connected to | Started | Hand-off capable |
|---|---|---|---|
| LibreOffice Writer / Calc / Impress | `wayland-0` (one `soffice.bin`, `kf6`, `QT_WAYLAND_RECONNECT=1` in its env) | yes | **yes** (Qt 6) |
| GIMP 3.2 | `wayland-0` (GTK 3) | yes | no |
| VS Code | `wayland-0` + an X11 connection to `:1` | yes | no |
| Thunderbird | `wayland-0`: Mozilla's launcher sets `MOZ_ENABLE_WAYLAND=1`, overriding upstream's `0` | yes | no |
| Chromium | `wayland-0` | yes | no |

**First-run screens:** none appear (screenshots in `check/out/`).

## Use

```bash
podman build -t localhost/gui-merge-webtop:kde -f Dockerfile .
podman run -d --name gm-webtop -p 13000:3000 -p 13001:3001 --shm-size=1g localhost/gui-merge-webtop:kde
# browser: https://<host>:13001   (http on 13000)
podman exec -u abc gm-webtop desktop-screenshot /tmp/shot.png
```

Two desktops of this image sharing apps between an agent and a human:
gui-merge's `tools/gm-pair.py up` (see `gui-merge/tools/README.md` in merge4os). It starts the containers with
`GM_ROLE=agent|human` and the pair's config at `/etc/gm/pair/pair.json`;
without them the image is a plain desktop.

For tfork, which runs under root podman, copy the image to root storage:
`podman save localhost/gui-merge-webtop:kde | sudo podman load`.

## Hand-off on this image

- **The first KDE experiments** (removed 2026-11-29; it and its results are in `feature/gui-merge` at `9a99209`): two containers of this image.
  - Plain switch: 51–60 ms per hand-off.
  - `lock-test.sh`: the lock coordinator with fencing, pre-emption and
    leases.
  - `gate-test.sh`: D-Bus and AT-SPI gating.
- **gui-merge's `tests/tfork`:** the real setting.
  - The image under the os4agent tfork stack: `clone --live` of the full
    desktop with LibreOffice open took 4.6 s.
  - `run.sh` (removed, as above): lock-driven hand-off between the source and its clone,
    59 ms median.
  - `path-a.sh` (removed, as above): moving the app *process* between them with CRIU,
    ≈0.8 s per move, round trip verified.

## Not done yet

- **GPU rendering:** untested; KWin's own screenshots need EGL. This was
  deliberately left for later.
- **Agent sandbox:** done since (`gm-agent-sandbox`; `gm-pair exec` runs
  every agent command through it).
