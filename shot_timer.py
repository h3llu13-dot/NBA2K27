"""
Shot Timer HUD for NBA 2K27

A practice aid for jump-shot timing. You set a release time (for example 0.410 s).
When you press your shoot button, an animated meter appears over the game and fills
toward your release point, with a green flash and a click right at that moment.
After the shot it shows how early or late you let go.

How it sits on the game: a borderless, click-through, always-on-top layer sized to
the game window. It finds the game by its process name (NBA2K27.exe) or a window you pick.
It only READS your controller and the HOME key. It never reads or writes game memory,
never injects into the game, and never presses or releases a button for you.

HOME shows / hides the settings panel.
"""

import ctypes
from ctypes import wintypes
import json
import math
import os
import queue
import struct
import sys
import tempfile
import threading
import time

IS_WIN = sys.platform == "win32"
PREVIEW = os.environ.get("SHOT_TIMER_PREVIEW")  # render screenshots on non-Windows for review

# Use physical pixels so Win32 window rectangles line up with Qt coordinates.
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QButtonGroup, QComboBox, QFrame, QGraphicsDropShadowEffect,
    QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

if IS_WIN:
    import winsound

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CONFIG_PATH = os.path.join(APP_DIR, "shot_timer_config.json")

# --------------------------------------------------------------------------- palette
ACCENT = "#2BE47A"
TEXT = "#E9EDF3"
MUTED = "#8B94A5"
WARN = "#FFB547"
BAD = "#FF5A5F"
FONT = "Segoe UI Variable Display" if IS_WIN else "DejaVu Sans"

# --------------------------------------------------------------------------- config
DEFAULT_CONFIG = {
    "profiles": {"Default": 0.41},
    "active": "Default",
    "button": "X",
    "offset_ms": 0,
    "sound": True,
    "flash": True,
    "window_exe": "",          # "" = auto-detect NBA 2K27
    "hold_ms": 120,            # ignore taps shorter than this (steals, passes)
    "enabled": True,           # END turns the overlay on / off
    "meter_y": 0.62,           # meter height on the game window (0 top, 1 bottom)
}


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = dict(DEFAULT_CONFIG, **json.load(f))
    except (OSError, ValueError, TypeError):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if not cfg["profiles"]:
        cfg["profiles"] = {"Default": 0.41}
    if cfg["active"] not in cfg["profiles"]:
        cfg["active"] = next(iter(cfg["profiles"]))
    if cfg["button"] not in BUTTONS:
        cfg["button"] = "X"
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------------- controller (XInput, read only)
BUTTONS = {"X": 0x4000, "A": 0x1000, "B": 0x2000, "Y": 0x8000, "RB": 0x0200, "LB": 0x0100}


class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
                ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", XINPUT_GAMEPAD)]


def _load_xinput():
    if not IS_WIN:
        return None
    for name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
        try:
            return getattr(ctypes.windll, name)
        except OSError:
            pass
    return None


XINPUT = _load_xinput()


def read_buttons():
    if XINPUT is None:
        return None, 0
    st = XINPUT_STATE()
    for i in range(4):
        if XINPUT.XInputGetState(i, ctypes.byref(st)) == 0:
            return i, st.Gamepad.wButtons
    return None, 0


# --------------------------------------------------------------------------- windows (titles, process names, rects only)
GAME_HINTS = ("nba2k", "nba 2k", "2k27")


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong), ("th32ProcessID", ctypes.c_ulong),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", ctypes.c_ulong),
                ("cntThreads", ctypes.c_ulong), ("th32ParentProcessID", ctypes.c_ulong),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_ulong),
                ("szExeFile", ctypes.c_wchar * 260)]


def process_names():
    """pid -> exe name for every running process. Uses a process snapshot, so it works even
    when the game runs as administrator (no handle to the game is opened)."""
    names = {}
    if not IS_WIN:
        return names
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return names
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            names[e.th32ProcessID] = e.szExeFile
            ok = kernel32.Process32NextW(snap, ctypes.byref(e))
    finally:
        kernel32.CloseHandle(snap)
    return names


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_elevated(pid):
    """True if the process runs as administrator, None if Windows won't tell us."""
    kernel32.OpenProcess.restype = wintypes.HANDLE
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        tok = wintypes.HANDLE()
        if not ctypes.windll.advapi32.OpenProcessToken(wintypes.HANDLE(h), 0x0008, ctypes.byref(tok)):  # TOKEN_QUERY
            return None
        try:
            elev = wintypes.DWORD()
            ret = wintypes.DWORD()
            if ctypes.windll.advapi32.GetTokenInformation(tok, 20, ctypes.byref(elev), 4, ctypes.byref(ret)):
                return bool(elev.value)
            return None
        finally:
            kernel32.CloseHandle(tok)
    finally:
        kernel32.CloseHandle(h)


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
                ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT),
                ("rcNormalPosition", wintypes.RECT)]


def _rect(hwnd):
    """Client area on screen. For a minimized window, its restored position."""
    if user32.IsIconic(hwnd):
        wp = WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(wp)
        user32.GetWindowPlacement(hwnd, ctypes.byref(wp))
        r = wp.rcNormalPosition
        return r.left, r.top, r.right - r.left, r.bottom - r.top
    r = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(r))
    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x, pt.y, r.right - r.left, r.bottom - r.top


def list_windows():
    """Every visible top-level window with a title (minimized ones too)."""
    if not IS_WIN:
        return []
    names = process_names()
    out = []
    own_pid = os.getpid()
    Proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, 4):  # skip owned popups
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == own_pid:
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if not n:
            return True
        b = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, b, n + 1)
        rect = _rect(hwnd)
        out.append({"hwnd": hwnd, "pid": pid.value, "title": b.value, "exe": names.get(pid.value, ""),
                    "rect": rect, "minimized": bool(user32.IsIconic(hwnd))})
        return True

    user32.EnumWindows(Proc(cb), 0)
    return out


def window_key(w):
    return w["exe"] or ("title:" + w["title"])


def looks_like_game(text):
    t = text.lower()
    return any(h in t for h in GAME_HINTS)


def find_game(choice):
    """Return (window or None, note). choice is "" for auto, an exe name, or "title:<title>"."""
    wins = list_windows()

    def best(ws):
        ws = [w for w in ws if w["rect"][2] >= 200 and w["rect"][3] >= 150] or ws
        return max(ws, key=lambda w: (not w["minimized"], w["rect"][2] * w["rect"][3])) if ws else None

    if choice:
        if choice.startswith("title:"):
            hit = best([w for w in wins if w["title"] == choice[6:]])
        else:
            hit = best([w for w in wins if w["exe"].lower() == choice.lower()])
        return hit, ""
    hit = best([w for w in wins if looks_like_game(w["exe"]) or looks_like_game(w["title"])])
    if hit:
        return hit, ""
    running = [n for n in process_names().values() if looks_like_game(n)]
    if running:
        return None, f"{running[0]} is running but its window isn't visible to Shot Timer"
    return None, ""


# --------------------------------------------------------------------------- sound
def _make_click():
    rate, dur, freq = 44100, 0.045, 1500
    n = int(rate * dur)
    data = b"".join(struct.pack("<h", int(24000 * (1 - i / n) * math.sin(2 * math.pi * freq * i / rate)))
                    for i in range(n))
    hdr = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + \
        struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(data))
    path = os.path.join(tempfile.gettempdir(), "shot_timer_click.wav")
    with open(path, "wb") as f:
        f.write(hdr + data)
    return path


CLICK = _make_click()


def play_click():
    if IS_WIN:
        winsound.PlaySound(CLICK, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)


# --------------------------------------------------------------------------- timing thread
class Settings:
    def __init__(self, cfg):
        self.target_s = cfg["profiles"][cfg["active"]]
        self.offset_ms = cfg["offset_ms"]
        self.button = cfg["button"]
        self.sound = cfg["sound"]
        self.flash = cfg["flash"]
        self.hold_ms = cfg.get("hold_ms", 120)
        self.enabled = cfg.get("enabled", True)


class Timer(threading.Thread):
    """Polls the controller and HOME key about every 1 ms. Fires the cue at press + target."""

    def __init__(self, s):
        super().__init__(daemon=True)
        self.s, self.events, self.running = s, queue.Queue(), True

    def run(self):
        if IS_WIN:
            ctypes.windll.winmm.timeBeginPeriod(1)
        held, t0, fired, shown, last_pad, home, end = False, 0.0, False, False, "init", False, False
        try:
            while self.running:
                if IS_WIN:
                    h = bool(user32.GetAsyncKeyState(0x24) & 0x8000)  # VK_HOME: panel
                    if h and not home:
                        self.events.put(("toggle", None))
                    home = h
                    e = bool(user32.GetAsyncKeyState(0x23) & 0x8000)  # VK_END: overlay on/off
                    if e and not end:
                        self.events.put(("enable", None))
                    end = e
                pad, btn = read_buttons()
                if pad != last_pad:
                    self.events.put(("pad", pad))
                    last_pad = pad
                down = bool(btn & BUTTONS.get(self.s.button, 0x4000))
                now = time.perf_counter()
                # Timing starts when the button goes down, but nothing shows until it has been
                # held past hold_ms, so quick taps (steals, passes) never trigger the meter.
                if down and not held:
                    held, t0, fired, shown = True, now, False, False
                elif held and down:
                    if not shown and self.s.enabled and now - t0 >= self.s.hold_ms / 1000:
                        shown = True
                        self.events.put(("press", t0))
                    if shown and not fired and now - t0 >= self.s.target_s - self.s.offset_ms / 1000:
                        fired = True
                        if self.s.sound:
                            play_click()
                        self.events.put(("cue", now))
                elif held and not down:
                    held = False
                    if shown:
                        self.events.put(("release", now - t0))
                time.sleep(0.001)
        finally:
            if IS_WIN:
                ctypes.windll.winmm.timeEndPeriod(1)


# --------------------------------------------------------------------------- HUD layer
class Hud(QWidget):
    """Game-sized, click-through, transparent layer over the game. Draws the release meter."""

    W, H = 340, 16

    def __init__(self, s):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.s = s
        self.meter_y = 0.62
        self.t0 = None          # press time
        self.released = None    # seconds held
        self.cue_at = None
        self.fade_until = 0.0
        self.toast = None
        self.tick = QTimer(self, interval=8, timeout=self.update)

    def place(self, rect):
        x, y, w, h = rect
        if self.geometry().getRect() != (x, y, w, h):
            self.setGeometry(x, y, w, h)

    def show_toast(self, text, color):
        self.toast = (text, color, time.perf_counter() + 1.2)
        self.tick.start()
        self.update()

    def on_press(self, t):
        self.t0, self.released, self.cue_at = t, None, None
        self.tick.start()

    def on_cue(self, t):
        self.cue_at = t

    def on_release(self, dur):
        self.released = dur
        self.fade_until = time.perf_counter() + 1.6

    def paintEvent(self, _):
        now = time.perf_counter()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if self.toast:
            text, color, until = self.toast
            if now > until:
                self.toast = None
            else:
                p.setOpacity(max(0.0, min(1.0, (until - now) / 0.4)))
                r = QRectF(self.width() / 2 - 110, self.height() * 0.08, 220, 40)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(10, 12, 18, 200))
                p.drawRoundedRect(r, 20, 20)
                p.setFont(QFont(FONT, 12, QFont.DemiBold))
                p.setPen(QColor(color))
                p.drawText(r, Qt.AlignCenter, text)
                p.setOpacity(1.0)
        if self.t0 is not None and self.released is not None and now > self.fade_until:
            self.t0 = None
        if self.t0 is None:
            if not self.toast:
                self.tick.stop()
            p.end()
            return
        if self.released is not None:
            p.setOpacity(max(0.0, min(1.0, (self.fade_until - now) / 0.5)))

        span = max(self.s.target_s * 1.35, 0.25)
        elapsed = self.released if self.released is not None else now - self.t0
        frac = min(elapsed / span, 1.0)
        tgt = self.s.target_s / span
        win = 0.015 / span

        cx = self.width() / 2
        top = self.height() * self.meter_y
        bar = QRectF(cx - self.W / 2, top, self.W, self.H)

        # backdrop
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(10, 12, 18, 170))
        p.drawRoundedRect(bar.adjusted(-14, -12, 14, 34), 14, 14)

        # track
        p.setBrush(QColor(255, 255, 255, 28))
        p.drawRoundedRect(bar, self.H / 2, self.H / 2)

        # green window around the target (+/- 15 ms)
        p.setBrush(QColor(43, 228, 122, 70))
        p.drawRect(QRectF(bar.left() + (tgt - win) * bar.width(), bar.top(), 2 * win * bar.width(), bar.height()))

        # fill
        hot = self.cue_at is not None and self.s.flash
        fill = QRectF(bar.left(), bar.top(), max(bar.height(), frac * bar.width()), bar.height())
        g = QLinearGradient(fill.topLeft(), fill.topRight())
        if hot:
            g.setColorAt(0, QColor("#1FB862"))
            g.setColorAt(1, QColor(ACCENT))
        else:
            g.setColorAt(0, QColor(255, 255, 255, 90))
            g.setColorAt(1, QColor(255, 255, 255, 210))
        clip = QPainterPath()
        clip.addRoundedRect(bar, self.H / 2, self.H / 2)
        p.setClipPath(clip)
        p.setBrush(g)
        p.drawRect(fill)
        p.setClipping(False)

        # glow pulse at the cue
        if hot and self.released is None:
            a = max(0.0, 1 - (now - self.cue_at) / 0.25)
            if a > 0:
                p.setPen(QPen(QColor(43, 228, 122, int(200 * a)), 3))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(bar.adjusted(-4, -4, 4, 4), self.H / 2 + 4, self.H / 2 + 4)

        # target tick
        tx = bar.left() + tgt * bar.width()
        p.setPen(QPen(QColor(TEXT), 2))
        p.drawLine(int(tx), int(bar.top() - 5), int(tx), int(bar.bottom() + 5))

        # result
        if self.released is not None:
            diff = (self.released - self.s.target_s) * 1000
            col = QColor(ACCENT if abs(diff) <= 15 else WARN if abs(diff) <= 40 else BAD)
            rx = bar.left() + frac * bar.width()
            p.setPen(QPen(col, 3))
            p.drawLine(int(rx), int(bar.top() - 7), int(rx), int(bar.bottom() + 7))
            word = "PERFECT" if abs(diff) <= 5 else ("LATE" if diff > 0 else "EARLY")
            txt = f"{self.released:.3f}s   {word}" + ("" if word == "PERFECT" else f" {abs(diff):.0f} ms")
            p.setFont(QFont(FONT, 11, QFont.DemiBold))
            p.drawText(QRectF(bar.left(), bar.bottom() + 6, bar.width(), 22), Qt.AlignCenter, txt)
        p.end()


# --------------------------------------------------------------------------- panel
def restart_as_admin():
    """Relaunch Shot Timer elevated (Windows shows its normal UAC prompt), then quit this copy."""
    if not IS_WIN:
        return
    if getattr(sys, "frozen", False):
        exe, args = sys.executable, ""
    else:
        exe, args = sys.executable, f'"{os.path.abspath(__file__)}"'
    if ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, APP_DIR, 1) > 32:
        QApplication.quit()


QSS = f"""
* {{ font-family: "{FONT}", "Segoe UI", sans-serif; color: {TEXT}; }}
#card {{ background: rgba(14,16,22,232); border: 1px solid rgba(255,255,255,22); border-radius: 18px; }}
QLabel#title {{ font-size: 12px; font-weight: 700; letter-spacing: 3px; color: {MUTED}; }}
QLabel#big {{ font-size: 44px; font-weight: 600; }}
QLabel#unit {{ font-size: 16px; color: {MUTED}; padding-bottom: 8px; }}
QLabel#cap {{ font-size: 11px; font-weight: 600; letter-spacing: 1.5px; color: {MUTED}; }}
QLabel#status {{ font-size: 12px; color: {MUTED}; }}
QLabel#hint {{ font-size: 11px; color: #5D6574; }}
QPushButton {{ background: rgba(255,255,255,14); border: 1px solid rgba(255,255,255,18);
              border-radius: 10px; padding: 7px 12px; font-size: 13px; }}
QPushButton:hover {{ background: rgba(255,255,255,30); }}
QPushButton:pressed {{ background: rgba(255,255,255,8); }}
QPushButton#round {{ border-radius: 20px; min-width: 40px; max-width: 40px; min-height: 40px; max-height: 40px;
                    padding: 0; font-size: 20px; font-weight: 600; }}
QPushButton#seg {{ border-radius: 8px; padding: 6px 0; min-width: 38px; font-weight: 600; }}
QPushButton#seg:checked, QPushButton#pill:checked {{ background: {ACCENT}; color: #06140C; border-color: {ACCENT}; }}
QPushButton#pill {{ border-radius: 10px; padding: 6px 10px; min-width: 52px; }}
QPushButton#close {{ background: transparent; border: none; color: {MUTED}; font-size: 16px; padding: 2px 6px; }}
QPushButton#close:hover {{ color: {TEXT}; }}
QComboBox, QSpinBox {{ background: rgba(255,255,255,12); border: 1px solid rgba(255,255,255,20);
              border-radius: 10px; padding: 4px 10px; min-height: 26px; font-size: 13px; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: #161922; border: 1px solid #2A2F3A; selection-background-color: #1d3a2a; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 0; }}
"""


def dot(color):
    return f'<span style="color:{color}">●</span>'


class Panel(QWidget):
    def __init__(self, cfg, s, hud):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.cfg, self.s, self.hud = cfg, s, hud
        self.game = None
        self.dragged = False
        self._drag = None
        self.setStyleSheet(QSS)

        card = QFrame(self, objectName="card")
        card.setGraphicsEffect(QGraphicsDropShadowEffect(card, blurRadius=40, offset=QPoint(0, 10),
                                                         color=QColor(0, 0, 0, 160)))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 14, 20, 26)
        outer.addWidget(card)
        v = QVBoxLayout(card)
        v.setContentsMargins(20, 16, 20, 16)
        v.setSpacing(12)

        # header
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("SHOT TIMER", objectName="title"))
        hdr.addStretch()
        self.pad_lbl = QLabel(objectName="status")
        hdr.addWidget(self.pad_lbl)
        x = QPushButton("✕", objectName="close", clicked=QApplication.quit)
        x.setToolTip("Quit")
        hdr.addWidget(x)
        v.addLayout(hdr)

        # big release time
        big = QHBoxLayout()
        big.addWidget(QPushButton("−", objectName="round", clicked=lambda: self.nudge(-0.005)))
        big.addStretch()
        self.big = QLabel(objectName="big")
        big.addWidget(self.big)
        big.addWidget(QLabel("s", objectName="unit"), 0, Qt.AlignBottom)
        big.addStretch()
        big.addWidget(QPushButton("+", objectName="round", clicked=lambda: self.nudge(0.005)))
        v.addLayout(big)
        self.last = QLabel("Take a shot to see your release", objectName="status", alignment=Qt.AlignCenter)
        v.addWidget(self.last)
        v.addWidget(self._sep())

        # jumper profiles
        v.addWidget(QLabel("JUMPER", objectName="cap"))
        row = QHBoxLayout()
        self.prof = QComboBox(editable=True)
        self.prof.addItems(list(cfg["profiles"]))
        self.prof.setCurrentText(cfg["active"])
        self.prof.activated.connect(self.select_profile)
        row.addWidget(self.prof, 1)
        row.addWidget(QPushButton("Save", clicked=self.save_profile))
        row.addWidget(QPushButton("Delete", clicked=self.delete_profile))
        v.addLayout(row)

        # shoot button
        v.addWidget(QLabel("SHOOT BUTTON", objectName="cap"))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.btn_group = QButtonGroup(self)
        for name in BUTTONS:
            b = QPushButton(name, objectName="seg", checkable=True)
            b.setChecked(name == s.button)
            self.btn_group.addButton(b)
            row.addWidget(b)
        self.btn_group.buttonClicked.connect(lambda b: self.set_attr("button", b.text()))
        v.addLayout(row)

        # offset + cue toggles
        row = QHBoxLayout()
        col = QVBoxLayout()
        col.addWidget(QLabel("LAG OFFSET", objectName="cap"))
        self.off = QSpinBox(minimum=-300, maximum=300, suffix=" ms", value=s.offset_ms)
        self.off.valueChanged.connect(lambda val: self.set_attr("offset_ms", val))
        self.off.setToolTip("Fire the cue this much earlier to make up for sound or display delay")
        col.addWidget(self.off)
        row.addLayout(col)
        row.addSpacing(6)
        col = QVBoxLayout()
        col.addWidget(QLabel("TAP FILTER", objectName="cap"))
        self.hold = QSpinBox(minimum=0, maximum=300, singleStep=10, suffix=" ms", value=s.hold_ms)
        self.hold.valueChanged.connect(lambda val: self.set_attr("hold_ms", val))
        self.hold.setToolTip("Presses shorter than this (steals, passes) never show the meter")
        col.addWidget(self.hold)
        row.addLayout(col)
        v.addLayout(row)
        row = QHBoxLayout()
        col = QVBoxLayout()
        col.addWidget(QLabel("CUE", objectName="cap"))
        tg = QHBoxLayout()
        for key, label in (("sound", "Sound"), ("flash", "Flash")):
            b = QPushButton(label, objectName="pill", checkable=True)
            b.setChecked(getattr(s, key))
            b.toggled.connect(lambda on, k=key: self.set_attr(k, on))
            tg.addWidget(b)
        tg.addWidget(QPushButton("Test", objectName="pill", clicked=self.test_cue))
        tg.addStretch()
        self.on_btn = QPushButton(objectName="pill", checkable=True, clicked=lambda: self.set_enabled(self.on_btn.isChecked()))
        self.on_btn.setToolTip("END turns the overlay on / off without opening this panel")
        self.on_btn.setMinimumWidth(112)
        tg.addWidget(self.on_btn)
        col.addLayout(tg)
        row.addLayout(col)
        v.addLayout(row)
        v.addWidget(self._sep())

        # game window
        v.addWidget(QLabel("GAME WINDOW", objectName="cap"))
        row = QHBoxLayout()
        self.win = QComboBox()
        self.win.activated.connect(self.pick_window)
        row.addWidget(self.win, 1)
        ref = QPushButton("↻", clicked=self.refresh_windows)
        ref.setToolTip("Refresh window list")
        row.addWidget(ref)
        v.addLayout(row)
        self.game_lbl = QLabel(objectName="status")
        self.game_lbl.setWordWrap(True)
        v.addWidget(self.game_lbl)
        self.admin_btn = QPushButton("Restart as admin", objectName="pill", clicked=restart_as_admin)
        self.admin_btn.hide()
        v.addWidget(self.admin_btn)
        v.addWidget(QLabel("HOME  panel   ·   END  overlay on / off   ·   drag to move", objectName="hint", alignment=Qt.AlignCenter))

        self.sync_enabled()
        self.setFixedWidth(420)
        self.refresh_windows()
        self.show_value()
        self.set_pad(None)

    @staticmethod
    def _sep():
        f = QFrame()
        f.setFixedHeight(1)
        f.setStyleSheet("background: rgba(255,255,255,18);")
        return f

    # settings
    def show_value(self):
        self.big.setText(f"{self.s.target_s:.3f}")

    def set_attr(self, key, val):
        setattr(self.s, key, val)
        self.cfg[key] = val
        save_config(self.cfg)

    def nudge(self, d):
        self.s.target_s = round(min(2.0, max(0.05, self.s.target_s + d)), 3)
        self.cfg["profiles"][self.cfg["active"]] = self.s.target_s
        save_config(self.cfg)
        self.show_value()

    def select_profile(self, *_):
        name = self.prof.currentText()
        if name in self.cfg["profiles"]:
            self.cfg["active"] = name
            self.s.target_s = self.cfg["profiles"][name]
            save_config(self.cfg)
            self.show_value()

    def save_profile(self):
        name = self.prof.currentText().strip() or "Default"
        self.cfg["profiles"][name] = self.s.target_s
        self.cfg["active"] = name
        if self.prof.findText(name) < 0:
            self.prof.addItem(name)
        save_config(self.cfg)

    def delete_profile(self):
        name = self.prof.currentText()
        if name in self.cfg["profiles"] and len(self.cfg["profiles"]) > 1:
            del self.cfg["profiles"][name]
            self.prof.removeItem(self.prof.findText(name))
            self.prof.setCurrentIndex(0)
            self.select_profile()

    def test_cue(self):
        """Play a demo of the meter: fill, cue, and a perfect release."""
        t = time.perf_counter()
        self.hud.on_press(t)
        ms = int(self.s.target_s * 1000)

        def cue():
            if self.s.sound:
                play_click()
            self.hud.on_cue(time.perf_counter())
        QTimer.singleShot(ms, cue)
        QTimer.singleShot(ms + 1, lambda: self.hud.on_release(self.s.target_s))

    def set_enabled(self, on):
        self.set_attr("enabled", on)
        self.sync_enabled()
        self.hud.show_toast("SHOT TIMER  ON" if on else "SHOT TIMER  OFF", ACCENT if on else MUTED)

    def sync_enabled(self):
        self.on_btn.setChecked(self.s.enabled)
        self.on_btn.setText("Overlay ON" if self.s.enabled else "Overlay OFF")

    # status
    def set_pad(self, idx):
        if XINPUT is None and not PREVIEW:
            self.pad_lbl.setText(f"{dot(BAD)} XInput missing")
        elif idx is None and not PREVIEW:
            self.pad_lbl.setText(f"{dot(WARN)} No controller")
        else:
            self.pad_lbl.setText(f"{dot(ACCENT)} Controller")

    def show_result(self, dur):
        diff = (dur - self.s.target_s) * 1000
        col = ACCENT if abs(diff) <= 15 else WARN if abs(diff) <= 40 else BAD
        word = "late" if diff > 0 else "early"
        self.last.setText(f'Last: <b style="color:{col}">{dur:.3f}s</b>  ({abs(diff):.0f} ms {word})')

    # game window
    def refresh_windows(self):
        cur = self.cfg.get("window_exe", "")
        self.win.clear()
        self.win.addItem("Auto-detect  (NBA 2K27)", "")
        seen = set()
        wins = sorted(list_windows(), key=lambda w: (not looks_like_game(w["exe"] + w["title"]), w["exe"].lower()))
        for w in wins:
            key = window_key(w)
            if key.lower() in seen:
                continue
            seen.add(key.lower())
            name = w["exe"] or "(protected)"
            label = f'{name}  ·  {w["title"][:34]}' + ("  (minimized)" if w["minimized"] else "")
            self.win.addItem(label, key)
        i = self.win.findData(cur)
        if i < 0 and cur:
            self.win.addItem(f"{cur.replace('title:', '')}  (not running)", cur)
            i = self.win.count() - 1
        self.win.setCurrentIndex(max(i, 0))

    def pick_window(self, i):
        self.cfg["window_exe"] = self.win.itemData(i) or ""
        save_config(self.cfg)
        self.dragged = False
        self.track()

    def track(self):
        g, note = find_game(self.cfg.get("window_exe", "")) if IS_WIN else (None, "")
        self.game = g
        need_admin = False
        if g:
            self.hud.place(g["rect"])
            name = g["exe"] or g["title"]
            msg = f'{dot(ACCENT)} Attached to {name}  ·  {g["rect"][2]}×{g["rect"][3]}'
            if g["minimized"]:
                msg = f"{dot(WARN)} {name} is minimized. Switch back to the game."
            if IS_WIN and not is_admin() and is_elevated(g["pid"]) is not False:
                need_admin = True
                msg += "<br>The game runs as administrator, so HOME may not work in game. Restart Shot Timer as admin."
            self.game_lbl.setText(msg)
        else:
            scr = QGuiApplication.primaryScreen().geometry()
            self.hud.place((scr.x(), scr.y(), scr.width(), scr.height()))
            if note:
                need_admin = IS_WIN and not is_admin()
                self.game_lbl.setText(f"{dot(WARN)} {note}. Try Restart as admin, or pick the game above.")
            else:
                want = (self.cfg.get("window_exe") or "NBA 2K27").replace("title:", "")
                self.game_lbl.setText(f"{dot(WARN)} {want} not found. Start the game, or pick its window above.")
        self.admin_btn.setVisible(need_admin)
        if not self.dragged and self.isVisible() and self._drag is None:
            self.move_to_game()

    def move_to_game(self):
        if self.game:
            x, y, _, _ = self.game["rect"]
            self.move(x + 24, y + 24)

    def toggle(self):
        if self.isVisible():
            self.hide()
            if IS_WIN and self.game:
                user32.SetForegroundWindow(self.game["hwnd"])
        else:
            self.refresh_windows()
            self.move_to_game()
            self.show()
            self.raise_()
            self.activateWindow()

    # dragging
    def mousePressEvent(self, e):
        self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            self.dragged = True
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e):
        self._drag = None


# --------------------------------------------------------------------------- app
def main():
    if not IS_WIN and not PREVIEW:
        sys.exit("Shot Timer runs on Windows.")
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    cfg = load_config()
    s = Settings(cfg)
    hud = Hud(s)
    hud.meter_y = cfg.get("meter_y", 0.62)
    panel = Panel(cfg, s, hud)
    timer = Timer(s)

    def pump():
        try:
            while True:
                kind, val = timer.events.get_nowait()
                if kind == "toggle":
                    panel.toggle()
                elif kind == "enable":
                    panel.set_enabled(not s.enabled)
                elif kind == "pad":
                    panel.set_pad(val)
                elif kind == "press":
                    hud.on_press(val)
                elif kind == "cue":
                    hud.on_cue(val)
                elif kind == "release":
                    hud.on_release(val)
                    panel.show_result(val)
        except queue.Empty:
            pass

    QTimer(app, interval=4, timeout=pump).start()
    QTimer(app, interval=750, timeout=panel.track).start()
    hud.show()
    panel.show()
    panel.track()
    if PREVIEW:
        return preview(app, panel, hud)
    timer.start()
    app.aboutToQuit.connect(lambda: (setattr(timer, "running", False), save_config(cfg)))
    sys.exit(app.exec())


def preview(app, panel, hud):
    """Save screenshots of the panel and the meter (design review only)."""
    out = PREVIEW
    panel.show_result(0.428)
    hud.place((0, 0, 700, 200))
    hud.meter_y = 0.3
    t = time.perf_counter()
    hud.on_press(t - 0.428)
    hud.on_cue(t - 0.02)
    hud.on_release(0.428)
    app.processEvents()
    panel.grab().save(os.path.join(out, "panel.png"))
    hud.grab().save(os.path.join(out, "meter_result.png"))
    hud.on_press(time.perf_counter() - 0.3)
    app.processEvents()
    hud.grab().save(os.path.join(out, "meter_filling.png"))


if __name__ == "__main__":
    main()
