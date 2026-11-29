"""Drop-in pyautogui shim for the Plasma 6 Wayland session.

It drives /usr/local/bin/kwin-input, which injects input through KWin's
org_kde_kwin_fake_input protocol. It has the same surface as the xdotool
shim of os4agent's ubuntu-img/kde, so pyautogui call strings built by the
OSWorld bench keep working unchanged.

Input goes to KWin, which routes it to whatever window is under the
pointer or focused, Wayland or Xwayland. Coordinates are KWin's global
logical coordinates; at scale 1 they equal screenshot pixels
(desktop-screenshot).

Runtime: run as the desktop user (abc) or root inside the container.
kwin-input talks to KWin at GM_KWIN_DISPLAY (default wayland-0), whatever
WAYLAND_DISPLAY says, in XDG_RUNTIME_DIR (default /config/.XDG).

gui-merge lock (gm-lockd). When GM_LOCK_APP is set (e.g. "libreoffice"):
  - Every input call is bracketed by begin/end requests to the coordinator at
    GM_LOCK_SOCKET (default /gm-lock/lockd.sock), as GM_LOCK_WHO (default
    "agent").
  - The epoch sent is the one recorded at the last observation:
    screenshot(), observe() or `gm-lock observe`.
  - If the agent doesn't hold the app, the call sends no input and raises
    LockHeld. That happens when the human holds it, when the agent is being
    pre-empted, or when ownership changed since the agent last looked.
  - The harness should re-observe and re-plan.
"""
import functools
import json
import os
import socket
import subprocess
import time

FAILSAFE = False  # pyautogui-compat attribute, no-op here
# Like real pyautogui: sleep PAUSE seconds after every call. Apps act on some
# input asynchronously; LibreOffice runs shortcut commands such as Ctrl+B
# after already-queued keys. Without a pause, `hotkey('ctrl','b');
# write('x')` types x before bold is toggled. Set pyautogui.PAUSE = 0 to
# disable.
PAUSE = 0.1

_ENV = {**os.environ,
        "WAYLAND_DISPLAY": os.environ.get("GM_KWIN_DISPLAY", "wayland-0"),
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/config/.XDG")}

_BUTTON = {"left": "left", "middle": "middle", "right": "right",
           1: "left", 2: "middle", 3: "right"}

# pyautogui key names -> Linux evdev keycodes (input-event-codes.h)
_KEYCODE = {
    "esc": 1, "escape": 1, "backspace": 14, "tab": 15, "enter": 28, "return": 28,
    "\n": 28, "\r": 28, "\t": 15, "space": 57, " ": 57,
    "ctrl": 29, "ctrlleft": 29, "ctrlright": 97,
    "shift": 42, "shiftleft": 42, "shiftright": 54,
    "alt": 56, "altleft": 56, "altright": 100, "option": 56,
    "win": 125, "winleft": 125, "winright": 126, "super": 125,
    "cmd": 125, "command": 125, "meta": 125, "apps": 127, "menu": 127,
    "capslock": 58, "numlock": 69, "scrolllock": 70,
    "printscreen": 99, "prtsc": 99, "prtscr": 99, "print": 99, "pause": 119,
    "insert": 110, "ins": 110, "delete": 111, "del": 111,
    "home": 102, "end": 107, "pageup": 104, "pgup": 104, "pagedown": 109, "pgdn": 109,
    "up": 103, "down": 108, "left": 105, "right": 106,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64, "f7": 65, "f8": 66,
    "f9": 67, "f10": 68, "f11": 87, "f12": 88,
    "-": 12, "=": 13, "[": 26, "]": 27, ";": 39, "'": 40, "`": 41, "\\": 43,
    ",": 51, ".": 52, "/": 53,
}
for _i, _c in enumerate("1234567890"):
    _KEYCODE[_c] = 2 + _i
for _row, _start in (("qwertyuiop", 16), ("asdfghjkl", 30), ("zxcvbnm", 44)):
    for _i, _c in enumerate(_row):
        _KEYCODE[_c] = _start + _i


# ---- gui-merge lock -------------------------------------------------------------
_LOCK_APP = os.environ.get("GM_LOCK_APP")
_LOCK_SOCK = os.environ.get("GM_LOCK_SOCKET", "/gm-lock/lockd.sock")
_LOCK_WHO = os.environ.get("GM_LOCK_WHO", "agent")
_lock_depth = 0


class LockHeld(RuntimeError):
    """Input refused: the agent does not hold GM_LOCK_APP. `.reply` has the coordinator's answer."""

    def __init__(self, reply):
        self.reply = reply
        super().__init__(f"{_LOCK_APP}: input refused ({reply.get('reason') or reply.get('error')}); "
                         f"owner={reply.get('owner')} epoch={reply.get('epoch')} -- re-observe and re-plan")


def _lock_req(req):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(30)
    s.connect(_LOCK_SOCK)
    s.sendall((json.dumps(req) + "\n").encode())
    buf = b""
    while not buf.endswith(b"\n"):
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    s.close()
    return json.loads(buf)


def _epoch_file():
    # GM_LOCK_EPOCH_DIR: gm-agent-sandbox gives each command a fresh runtime dir, so the
    # observed epoch lives in a directory that persists across the agent's commands
    d = os.environ.get("GM_LOCK_EPOCH_DIR", _ENV["XDG_RUNTIME_DIR"])
    return os.path.join(d, f"gm-lock-epoch-{_LOCK_APP}")


def observe():
    """Record the current epoch as what the agent last saw; returns the lock state (or None)."""
    if not _LOCK_APP:
        return None
    st = _lock_req({"op": "status"})["apps"][_LOCK_APP]
    with open(_epoch_file(), "w") as f:
        f.write(str(st["epoch"]))
    return st


def _observed_epoch():
    try:
        with open(_epoch_file()) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _guarded(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        global _lock_depth
        if not _LOCK_APP or _lock_depth:
            return fn(*args, **kwargs)
        r = _lock_req({"op": "begin", "app": _LOCK_APP, "who": _LOCK_WHO, "epoch": _observed_epoch()})
        if not r.get("ok"):
            raise LockHeld(r)
        _lock_depth += 1
        try:
            return fn(*args, **kwargs)
        finally:
            _lock_depth -= 1
            _lock_req({"op": "end", "app": _LOCK_APP, "token": r["token"]})
    return wrapper


def _run(*args, capture=False):
    r = subprocess.run(["kwin-input", *map(str, args)], env=_ENV,
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"kwin-input {' '.join(map(str, args))}: {r.stderr.strip()}")
    if capture:
        return r.stdout
    if PAUSE:
        time.sleep(PAUSE)
    return None


def _code(key):
    """Keycode for a named key, or None for a character to type as text."""
    if isinstance(key, int):
        return key
    k = str(key)
    if k.lower() in _KEYCODE and (len(k) > 1 or not k.isupper()):
        return _KEYCODE[k.lower()]
    return None


@_guarded
def moveTo(x, y, duration=0.0, **_kw):
    _run("abs", int(x), int(y))
    if duration:
        time.sleep(duration)


def _maybe_move(x, y):
    if x is not None and y is not None:
        return ["abs", int(x), int(y)]
    return []


@_guarded
def click(x=None, y=None, clicks=1, interval=0.0, button="left", **_kw):
    btn = _BUTTON.get(button, "left")
    if interval:
        args = _maybe_move(x, y)
        for i in range(int(clicks)):
            args += ["click", btn, 1] + (["sleep", int(interval * 1000)] if i + 1 < clicks else [])
        _run(*args)
    else:
        _run(*_maybe_move(x, y), "click", btn, int(clicks))


@_guarded
def rightClick(x=None, y=None, **kw):
    click(x, y, button="right", **kw)


@_guarded
def middleClick(x=None, y=None, **kw):
    click(x, y, button="middle", **kw)


@_guarded
def doubleClick(x=None, y=None, **kw):
    click(x, y, clicks=2, **kw)


@_guarded
def tripleClick(x=None, y=None, **kw):
    click(x, y, clicks=3, **kw)


@_guarded
def mouseDown(x=None, y=None, button="left", **_kw):
    _run(*_maybe_move(x, y), "btn", _BUTTON.get(button, "left"), 1)


@_guarded
def mouseUp(x=None, y=None, button="left", **_kw):
    _run(*_maybe_move(x, y), "btn", _BUTTON.get(button, "left"), 0)


@_guarded
def dragTo(x, y, duration=0.0, button="left", **_kw):
    btn = _BUTTON.get(button, "left")
    x0, y0 = position()
    steps = max(int(duration / 0.02), 1) if duration else 8
    args = ["btn", btn, 1]
    for i in range(1, steps + 1):
        args += ["abs", int(x0 + (x - x0) * i / steps), int(y0 + (y - y0) * i / steps),
                 "sleep", int(duration * 1000 / steps) if duration else 10]
    args += ["btn", btn, 0]
    _run(*args)


@_guarded
def scroll(clicks, x=None, y=None, **_kw):
    # pyautogui: positive = up. Wayland axis: positive = down. 15 = one notch.
    _run(*_maybe_move(x, y), "axis", "v", -15 * int(clicks))


@_guarded
def hscroll(clicks, x=None, y=None, **_kw):
    _run(*_maybe_move(x, y), "axis", "h", 15 * int(clicks))


@_guarded
def write(text, interval=0.0, **_kw):
    text = str(text)
    if not interval:
        _run("text", text)
        return
    args = []
    for ch in text:
        args += ["text", ch, "sleep", int(interval * 1000)]
    _run(*args)


typewrite = write  # pyautogui alias


@_guarded
def press(key, presses=1, interval=0.0, **_kw):
    keys = key if isinstance(key, (list, tuple)) else [key]
    args = []
    for _ in range(int(presses)):
        for k in keys:
            code = _code(k)
            args += ["tap", code] if code is not None else ["text", str(k)]
            if interval:
                args += ["sleep", int(interval * 1000)]
    _run(*args)


@_guarded
def keyDown(key, **_kw):
    code = _code(key)
    if code is None:
        raise ValueError(f"keyDown: no keycode for {key!r}")
    _run("key", code, 1)


@_guarded
def keyUp(key, **_kw):
    code = _code(key)
    if code is None:
        raise ValueError(f"keyUp: no keycode for {key!r}")
    _run("key", code, 0)


@_guarded
def hotkey(*keys, interval=0.0, **_kw):
    codes = []
    for k in keys:
        code = _code(k)
        if code is None:
            code = _code(str(k).lower())  # ctrl+'C' -> ctrl+c
        if code is None:
            raise ValueError(f"hotkey: no keycode for {k!r}")
        codes.append(code)
    gap = ["sleep", int(interval * 1000)] if interval else []
    args = []
    for c in codes:
        args += ["key", c, 1] + gap
    for c in reversed(codes):
        args += ["key", c, 0]
    _run(*args)


def position():
    try:
        x, y = _run("pos", capture=True).split()
        return (int(x), int(y))
    except Exception:
        return (0, 0)


def size():
    try:
        w, h = _run("size", capture=True).split()
        return (int(w), int(h))
    except Exception:
        return (1920, 1080)


def screenshot(imageFilename=None, **_kw):
    """Save a PNG of the desktop (Selkies' compositor) and return its path.
    With GM_LOCK_APP set, this is also the observation point for lock fencing."""
    path = imageFilename or "/tmp/pyautogui-screenshot.png"
    observe()
    subprocess.run(["desktop-screenshot", path], env=_ENV, check=True)
    return path
