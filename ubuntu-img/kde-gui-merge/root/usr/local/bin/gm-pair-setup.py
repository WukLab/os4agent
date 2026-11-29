#!/usr/bin/env python3
"""gm-pair-setup: wire this desktop into an agent/human pair, at container start (as root).

Run by /custom-cont-init.d/50-gm-pair, before the desktop session starts.
If gm-pair started the container as half of a pair (GM_ROLE=agent|human,
the config at /etc/gm/pair/pair.json):
  - every launcher of a shared app gets a user-level override,
    ~/.local/share/applications/ID.desktop (and the copy on ~/Desktop, if
    there is one), whose Exec is gm-pair-launch --launcher ID APP %U. Its
    other actions ("New Window"...) are dropped, as is D-Bus activation, so
    nothing starts a second, unshared copy;
  - the session's autostart gets gm-pair-session (through gm-respawn);
  - ~/Documents (a folder gm-pair mounts from the host, synced with the
    other desktop) belongs to the desktop user, whatever uid abc has.
Otherwise (a plain desktop) it undoes all of that. Files it wrote carry
X-GM-Pair=true; nothing else is touched.
"""
import json
import os
import pwd
import shutil

CONF = os.environ.get("GM_PAIR_CONF", "/etc/gm/pair/pair.json")
HOME = "/config"
APPS = f"{HOME}/.local/share/applications"
DESKTOP = f"{HOME}/Desktop"
AUTOSTART = f"{HOME}/.config/autostart/gm-pair-session.desktop"
SYSTEM = "/usr/share/applications"
MARK = "X-GM-Pair=true"


def ours(path):
    try:
        with open(path) as f:
            return MARK in f.read().splitlines()
    except OSError:
        return False


def rewrite(src, launcher, app):
    out, section, code = [], None, ""
    with open(src) as f:
        lines = f.read().splitlines()
    for line in lines:
        if line.startswith("[Desktop Entry]") or line.startswith("Exec="):
            for c in ("%U", "%F", "%u", "%f"):
                if line.startswith("Exec=") and c in line and section == "[Desktop Entry]":
                    code = code or c
        if line.startswith("["):
            section = line.strip()
    section = None
    for line in lines:
        if line.startswith("["):
            if section == "[Desktop Entry]":
                while out and not out[-1].strip():
                    out.pop()
                out += [MARK, f"X-GM-Pair-App={app}"]
            section = line.strip()
            if section != "[Desktop Entry]":
                continue
        if section != "[Desktop Entry]":
            continue                                  # [Desktop Action ...]: dropped
        if line.startswith("Exec="):
            line = f"Exec=/usr/local/bin/gm-pair-launch --launcher {launcher} {app} {code}".rstrip()
        elif line.split("=", 1)[0] in ("TryExec", "DBusActivatable", "Actions"):
            continue
        out.append(line)
    if section == "[Desktop Entry]":
        out += [MARK, f"X-GM-Pair-App={app}"]
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out) + "\n"


def write(path, text, mode, uid, gid):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)
    os.chown(path, uid, gid)


def main():
    abc = pwd.getpwnam("abc")
    uid, gid = abc.pw_uid, abc.pw_gid
    removed = 0
    for d in (APPS, DESKTOP):                         # undo the last wiring
        if not os.path.isdir(d):
            continue
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if n.endswith(".desktop") and ours(p):
                os.remove(p)
                removed += 1
                if d == DESKTOP and os.path.exists(os.path.join(SYSTEM, n)):
                    shutil.copy(os.path.join(SYSTEM, n), p)   # the plain icon 10-seed-desktop put there
                    os.chmod(p, 0o755)
                    os.chown(p, uid, gid)
    if os.path.exists(AUTOSTART):
        os.remove(AUTOSTART)
    role = os.environ.get("GM_ROLE")
    try:
        with open(CONF) as f:
            conf = json.load(f)
    except (OSError, ValueError):
        conf = None
    if role not in ("agent", "human") or not conf:
        print(f"gm-pair-setup: not part of a pair (GM_ROLE={role!r}, config {'found' if conf else 'missing'}); "
              f"{removed} launcher overrides removed")
        return
    docs = (conf.get("documents") or {}).get("dir", f"{HOME}/Documents")
    os.makedirs(docs, exist_ok=True)
    if os.stat(docs).st_uid != uid:
        for d, dirs, files in os.walk(docs):
            for n in [d] + [os.path.join(d, x) for x in dirs + files]:
                os.lchown(n, uid, gid)
    done = []
    for app in conf.get("apps", []):
        for launcher in app.get("launchers", []):
            src = os.path.join(SYSTEM, f"{launcher}.desktop")
            if not os.path.exists(src):
                print(f"gm-pair-setup: {app['name']}: no launcher {src}")
                continue
            text = rewrite(src, launcher, app["name"])
            write(os.path.join(APPS, f"{launcher}.desktop"), text, 0o644, uid, gid)
            if os.path.exists(os.path.join(DESKTOP, f"{launcher}.desktop")):
                write(os.path.join(DESKTOP, f"{launcher}.desktop"), text, 0o755, uid, gid)
            done.append(launcher)
    write(AUTOSTART, "\n".join(["[Desktop Entry]", "Type=Application", "Name=gm-pair-session",
                                "Exec=/usr/local/bin/gm-respawn gm-pair-session /usr/local/bin/gm-pair-session",
                                "X-KDE-AutostartScript=true", "NoDisplay=true", MARK]) + "\n", 0o644, uid, gid)
    for d in (f"{HOME}/.local", f"{HOME}/.local/share", APPS, f"{HOME}/.config/autostart"):
        os.chown(d, uid, gid)
    print(f"gm-pair-setup: the {role}'s desktop of pair {conf.get('name')}; launchers: {', '.join(done) or '-'}")


if __name__ == "__main__":
    main()
