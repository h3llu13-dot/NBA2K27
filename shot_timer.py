"""
Shot Timer HUD for NBA 2K27

A practice aid for jump-shot timing. You set a release time (for example 0.410 s).
When you press your shoot button, an animated meter appears over the game and fills
toward your release point, with a green flash and a click right at that moment.
After the shot it shows how early or late you let go.

How it sits on the game: a borderless, click-through, always-on-top layer sized to
the game window. It finds the game by its process name (NBA2K27.exe) or a window you pick.
It does not read or write game memory and does not inject into the game process.

By default it only READS your controller and the HOME / END keys. Optional Auto-Release
and the standalone Xbox Macro (both off by default) are for offline / practice only:
they mirror your Xbox pad through a ViGEm virtual controller and clear the shoot button
at your release time. Keyboard KEYUP remains a fallback. HidHide is recommended so the
game / Xbox Remote Play sees only the virtual pad. Optional OCR Learn (off by default)
reads the on-screen timing flash after release for Adaptive-style hold nudges — never
as the release trigger.

HOME hides or shows the single Macro window (Full settings expand in-place).
Use --xbox-macro to start with Macro ON.
"""

import argparse
import asyncio
import ctypes
from ctypes import wintypes
import json
import math
import os
import queue
import re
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
    QApplication, QButtonGroup, QColorDialog, QComboBox, QDialog, QFontComboBox, QFrame,
    QGraphicsDropShadowEffect, QGridLayout, QHBoxLayout, QLabel, QLayout, QLineEdit, QPushButton,
    QSizePolicy, QSlider, QSpinBox, QVBoxLayout, QWidget,
)

if IS_WIN:
    import winsound

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    gdi32 = ctypes.windll.gdi32

APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CONFIG_PATH = os.path.join(APP_DIR, "shot_timer_config.json")
DEBUG_LOG_PATH = os.path.join(APP_DIR, "shot_timer_debug.log")
DEBUG_LOG = os.environ.get("SHOT_TIMER_DEBUG", "").strip() not in ("", "0", "false", "False")

# Shared game window for overlay + optional meter pixel sampling (updated by Panel.track).
# Never used for process-memory reads — hwnd/rect only for screen capture.
GAME_TARGET = {"hwnd": None, "rect": None, "exe": ""}

# Cue source: open-loop timer (default), on-screen meter pixels, or whichever fires first.
CUE_MODES = ("timer", "meter", "both")
CUE_MODE_LABELS = [("timer", "Timer"), ("meter", "Meter"), ("both", "Both")]


def debug_log(msg):
    """Append one diagnostic line (hold/cue/feeder). Enabled via SHOT_TIMER_DEBUG=1 or when Auto/Macro is on."""
    if not DEBUG_LOG and not getattr(debug_log, "_force", False):
        return
    try:
        with open(DEBUG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def set_game_target(game):
    """Publish the attached game window for the timer thread (screen capture only)."""
    if game:
        GAME_TARGET["hwnd"] = int(game["hwnd"])
        GAME_TARGET["rect"] = tuple(game["rect"])
        GAME_TARGET["exe"] = game.get("exe") or ""
    else:
        GAME_TARGET["hwnd"] = None
        GAME_TARGET["rect"] = None
        GAME_TARGET["exe"] = ""

# --------------------------------------------------------------------------- palette
WARN = "#FFB547"
BAD = "#FF5A5F"
FONT = "Segoe UI Variable Display" if IS_WIN else "DejaVu Sans"

# --------------------------------------------------------------------------- config
# Archetype presets (catch-and-shoot style bases from overlay sources).
ARCHETYPES = {
    "custom": None,                 # keep whatever release the user set
    "catch_and_shoot": 0.35,        # short guard / quick release
    "tall_forward": 0.45,
    "medium_wing": 0.40,
}
ARCHETYPE_LABELS = [
    ("custom", "Custom"),
    ("catch_and_shoot", "Catch & Shoot (0.35s)"),
    ("tall_forward", "Tall Forward (0.45s)"),
    ("medium_wing", "Medium Wing (0.40s)"),
]
# Keyboard VK codes for optional Auto-Release key-up (letters / common keys).
KEYBOARD_SHOOT_KEYS = {
    "X": 0x58, "A": 0x41, "B": 0x42, "Y": 0x59, "Z": 0x5A,
    "SPACE": 0x20, "SHIFT": 0x10, "CTRL": 0x11,
}

DEFAULT_CONFIG = {
    "release": 0.41,
    "button": "X",
    "offset_ms": 0,
    "sound": True,
    "flash": True,
    "window_exe": "",          # "" = auto-detect NBA 2K27
    "hold_ms": 120,            # ignore taps shorter than this (steals, passes)
    "enabled": True,           # END turns the overlay on / off
    "archetype": "custom",     # preset that can overwrite release
    "animation_speed": 1.0,    # multiplies release for the live target
    "auto_release": False,     # opt-in: ViGEm pad + keyboard release at cue (practice only)
    "xbox_macro": False,       # standalone Xbox Macro path (same feeder backend)
    "keyboard_shoot": "X",     # keyboard KEYUP fallback when Auto-Release / macro fires
    "cue_mode": "timer",       # timer | meter | both — meter uses on-screen pixels only (no game memory)
    "adaptive_learn": False,   # nudge release from HUD early/late (+ meter vs timer when Both)
    # ONE Learn ON (feedback only — never the release cue). Fuses Word + Meter.
    "ocr_learn": False,        # single Learn toggle: Early +5 / Excellent 0 / Late −5
    "learn_word": False,       # legacy mirror of ocr_learn (always equal)
    "learn_meter": False,      # legacy mirror of ocr_learn (always equal)
    # Client-area fractions [x0, y0, x1, y1] for the timing-text ROI (center / upper-mid by default).
    # Wide enough for Early/Late flash glyphs; avoid jersey-wide chrome.
    "ocr_roi": [0.25, 0.14, 0.75, 0.44],
    "macro_width": 520,        # Macro card width when Full settings is open (drag edge to change)
    # Extra hold for run / step-jump / contested: open-loop standing timing is too short for those anims.
    "motion_extra_ms": 140,    # added to cue when left stick engaged during the hold
    "contested_hold": False,   # when ON, always add motion_extra_ms (guarded standing / no stick)
    "theme": {},               # look of the panel and meter, see DEFAULT_THEME
}


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        cfg = dict(DEFAULT_CONFIG, **raw)
    except (OSError, ValueError, TypeError):
        raw, cfg = {}, json.loads(json.dumps(DEFAULT_CONFIG))
    # older versions kept per-jumper profiles: keep the one that was in use
    profiles = cfg.pop("profiles", None)
    active = cfg.pop("active", None)
    if isinstance(profiles, dict) and profiles and "release" not in raw:
        cfg["release"] = profiles.get(active, next(iter(profiles.values())))
    cfg.pop("meter_y", None)
    try:
        cfg["release"] = min(2.0, max(0.05, float(cfg["release"])))
    except (TypeError, ValueError):
        cfg["release"] = 0.41
    if cfg["button"] not in BUTTONS:
        cfg["button"] = "X"
    if cfg.get("archetype") not in ARCHETYPES:
        cfg["archetype"] = "custom"
    try:
        cfg["animation_speed"] = min(2.0, max(0.5, float(cfg.get("animation_speed", 1.0))))
    except (TypeError, ValueError):
        cfg["animation_speed"] = 1.0
    cfg["auto_release"] = bool(cfg.get("auto_release", False))
    cfg["xbox_macro"] = bool(cfg.get("xbox_macro", False))
    key = str(cfg.get("keyboard_shoot", "X")).upper()
    cfg["keyboard_shoot"] = key if key in KEYBOARD_SHOOT_KEYS else "X"
    mode = str(cfg.get("cue_mode", "timer")).lower().strip()
    cfg["cue_mode"] = mode if mode in CUE_MODES else "timer"
    cfg["adaptive_learn"] = bool(cfg.get("adaptive_learn", False))
    # ONE Learn ON — fuse Word+Meter. Any legacy split toggle turns Learn on.
    learn_on = bool(
        cfg.get("ocr_learn", False)
        or cfg.get("learn_word", False)
        or cfg.get("learn_meter", False)
    )
    cfg["ocr_learn"] = learn_on
    cfg["learn_word"] = learn_on   # legacy mirrors (always equal)
    cfg["learn_meter"] = learn_on
    # Grade Learn owns the dial — Adaptive must not fight it.
    if cfg["ocr_learn"]:
        cfg["adaptive_learn"] = False
    cfg["ocr_roi"] = _clean_ocr_roi(cfg.get("ocr_roi"))
    cfg["macro_width"] = _clean_macro_width(cfg.get("macro_width"))
    try:
        cfg["motion_extra_ms"] = int(min(400, max(0, int(cfg.get("motion_extra_ms", 140)))))
    except (TypeError, ValueError):
        cfg["motion_extra_ms"] = 140
    cfg["contested_hold"] = bool(cfg.get("contested_hold", False))
    # One-time rescue: Learn used to nudge from auto timer cues and could pin release at 0.05.
    if float(cfg.get("release", 0.41)) <= 0.051:
        cfg["release"] = 0.35
        cfg["adaptive_learn"] = False
        cfg["learn_word"] = False
        cfg["learn_meter"] = False
        cfg["ocr_learn"] = False
    return cfg


def _clean_macro_width(raw):
    """Card width when Full settings is open (px). Compact Macro stays 360."""
    try:
        return int(min(900, max(420, int(raw))))
    except (TypeError, ValueError):
        return 520


# Legacy ROIs that pulled jersey red / gray UI or starved Late text.
_LEGACY_OCR_ROIS = {
    (0.18, 0.2, 0.82, 0.55),
    (0.18, 0.20, 0.82, 0.55),
    (0.3, 0.18, 0.7, 0.4),
    (0.30, 0.18, 0.70, 0.40),
    (0.32, 0.22, 0.68, 0.36),  # too tight — WinRT missed Late glyphs
}


def _clean_ocr_roi(raw):
    """Normalize OCR ROI to four clamped fractions of the game client area."""
    default = list(DEFAULT_CONFIG["ocr_roi"])
    try:
        vals = [float(x) for x in list(raw)[:4]]
    except (TypeError, ValueError):
        return default
    if len(vals) < 4:
        return default
    x0, y0, x1, y1 = [min(0.98, max(0.0, v)) for v in vals]
    if x1 - x0 < 0.10 or y1 - y0 < 0.08:
        return default
    cleaned = [round(x0, 3), round(y0, 3), round(x1, 3), round(y1, 3)]
    # Auto-migrate the jersey-wide default to the flash-text band.
    if tuple(cleaned) in _LEGACY_OCR_ROIS:
        return default
    return cleaned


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

def read_pad_state(skip=frozenset()):
    """Return (slot, gamepad_struct) for the first connected pad not in skip, or (None, None)."""
    if XINPUT is None:
        return None, None
    st = XINPUT_STATE()
    for i in range(4):
        if i in skip:
            continue
        if XINPUT.XInputGetState(i, ctypes.byref(st)) == 0:
            # Copy fields — the ctypes buffer is reused on the next call.
            g = st.Gamepad
            return i, XINPUT_GAMEPAD(g.wButtons, g.bLeftTrigger, g.bRightTrigger,
                                     g.sThumbLX, g.sThumbLY, g.sThumbRX, g.sThumbRY)
    return None, None


def read_buttons(skip=frozenset()):
    idx, pad = read_pad_state(skip)
    return idx, (pad.wButtons if pad else 0)


def connected_pad_slots():
    if XINPUT is None:
        return set()
    st = XINPUT_STATE()
    return {i for i in range(4) if XINPUT.XInputGetState(i, ctypes.byref(st)) == 0}


def remote_play_running():
    """True if an Xbox Remote Play / cloud client process name is visible."""
    if not IS_WIN:
        return False
    hints = ("xboxpcapp", "gamingservices", "xboxapp", "remoteplay", "xbox cloud")
    for name in process_names().values():
        low = name.lower()
        if any(h in low for h in hints):
            return True
    return False


# --------------------------------------------------------------------------- Auto-Release: keyboard fallback + ViGEm pad feeder
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def send_key_up(vk):
    """Release a virtual key via SendInput (KEYUP). No-op off Windows or on bad vk."""
    if not IS_WIN or not vk:
        return False
    inp = INPUT(type=1)  # INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0x0002, time=0, dwExtraInfo=0)  # KEYEVENTF_KEYUP
    return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1


def send_key_tap(vk):
    """KEYDOWN then KEYUP — stronger keyboard fallback if the game listens for a full edge."""
    if not IS_WIN or not vk:
        return False
    down = INPUT(type=1)
    down.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
    up = INPUT(type=1)
    up.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0x0002, time=0, dwExtraInfo=0)
    arr = (INPUT * 2)(down, up)
    return user32.SendInput(2, ctypes.byref(arr), ctypes.sizeof(INPUT)) == 2


def effective_release(release, animation_speed):
    """Release time after animation-speed multiplier (clamped like the panel)."""
    try:
        return min(2.0, max(0.05, float(release) * float(animation_speed)))
    except (TypeError, ValueError):
        return 0.41


def hidhide_present():
    """Best-effort: HidHide service or CLI on PATH / Program Files."""
    if not IS_WIN:
        return False
    try:
        import shutil
        if shutil.which("HidHideCLI") or shutil.which("HidHideCLI.exe"):
            return True
    except Exception:
        pass
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        if os.path.isfile(os.path.join(base, "Nefarius Software Solutions", "HidHide", "x64", "HidHideCLI.exe")):
            return True
        if os.path.isfile(os.path.join(base, "Nefarius Software Solutions", "HidHide", "HidHideCLI.exe")):
            return True
    return False


class PadFeeder:
    """Mirror a physical XInput pad onto a ViGEm virtual Xbox 360 controller.

    While suppress_shoot is set, the configured shoot button is cleared on the virtual
    report even if the physical button is still held — that is pad Auto-Release.
    Requires ViGEmBus on the machine. HidHide is recommended so games see only the virtual pad.
    """

    # Keep last physical sample this long when XInput briefly drops mid-shot (stepback / stick).
    MISS_GRACE_S = 0.12
    # While shoot is latched (jumper in progress), never drop the last sample / reset ViGEm.
    LATCH_MISS_GRACE_S = 2.5

    def __init__(self):
        self.gamepad = None
        self.virtual_slots = set()
        self.physical_index = None
        self.suppress_shoot = False
        # While True, force shoot held on the virtual pad until suppress/clear (latched shot).
        self.latch_shoot = False
        self.status = "off"          # off | ready | mirroring | error
        self.detail = ""
        self._lock = threading.Lock()
        self._wanted = False
        self._last_pad = None
        self._last_idx = None
        self._miss_since = None
        self._vg_btn_cache = {}

    @property
    def active(self):
        return self.gamepad is not None

    def set_wanted(self, on):
        """Enable or disable the feeder from the UI / settings."""
        with self._lock:
            self._wanted = bool(on)
            if not self._wanted:
                self._shutdown_locked()
            elif self.gamepad is None:
                self._start_locked()

    def _start_locked(self):
        if not IS_WIN:
            self.status, self.detail = "error", "Pad feeder needs Windows"
            return
        before = connected_pad_slots()
        try:
            import vgamepad as vg
            self.gamepad = vg.VX360Gamepad()
            self.gamepad.reset()
            self.gamepad.update()
        except Exception as e:
            self.gamepad = None
            self.status = "error"
            msg = str(e)
            if "VIGEM" in msg.upper() or "bus" in msg.lower() or "connect" in msg.lower():
                self.detail = "Install ViGEmBus, then restart"
            else:
                self.detail = f"vgamepad: {msg[:80]}"
            return
        time.sleep(0.2)  # let XInput enumerate the virtual slot
        after = connected_pad_slots()
        self.virtual_slots = after - before
        self.status = "ready"
        self.detail = "ViGEm virtual pad ready"
        if not self.virtual_slots:
            self.detail += " · could not fingerprint virtual XInput slot (HidHide still recommended)"
        if not hidhide_present():
            self.detail += " · install HidHide so the game sees only the virtual pad"
        if remote_play_running():
            self.detail += " · Xbox Remote / cloud client detected"

    def _shutdown_locked(self):
        g = self.gamepad
        self.gamepad = None
        self.virtual_slots = set()
        self.physical_index = None
        self.suppress_shoot = False
        self.latch_shoot = False
        self._last_pad = None
        self._last_idx = None
        self._miss_since = None
        self.status = "off"
        self.detail = ""
        if g is not None:
            try:
                g.reset()
                g.update()
            except Exception:
                pass
            try:
                del g
            except Exception:
                pass

    def force_release_shoot(self, shoot_button="X"):
        """Arm suppress and immediately push several cleared reports so the game sees KEY-up."""
        self.latch_shoot = False
        self.suppress_shoot = True
        self._push_suppressed(shoot_button, bursts=24)

    def clear_suppress(self):
        self.suppress_shoot = False

    def set_latch_shoot(self, on):
        """Latch shoot on the virtual pad through stick noise until cue or real release."""
        with self._lock:
            self.latch_shoot = bool(on)
            if not self.latch_shoot and not self.suppress_shoot:
                pass  # next tick mirrors physical as-is

    def _vg_shoot_btn(self, shoot_button):
        """Cached vgamepad enum for the configured shoot face button."""
        if shoot_button in self._vg_btn_cache:
            return self._vg_btn_cache[shoot_button]
        try:
            import vgamepad as vg
            btn_map = {
                "X": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
                "A": vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
                "B": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
                "Y": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
                "LB": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
                "RB": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
            }
            vg_btn = btn_map.get(shoot_button)
        except Exception:
            vg_btn = None
        self._vg_btn_cache[shoot_button] = vg_btn
        return vg_btn

    def _write_report_locked(self, pad, shoot_button, force_clear_shoot=False):
        """Write one virtual report from a physical pad sample. Caller holds lock."""
        mask = BUTTONS.get(shoot_button, 0x4000)
        buttons = pad.wButtons
        # Hold shoot steady while latched so stepback/XInput flicker cannot re-edge X in-game.
        latch = self.latch_shoot and not (force_clear_shoot or self.suppress_shoot)
        if latch:
            buttons |= mask
        if force_clear_shoot or self.suppress_shoot:
            buttons &= ~mask
        report = self.gamepad.report
        report.wButtons = buttons
        report.bLeftTrigger = pad.bLeftTrigger
        report.bRightTrigger = pad.bRightTrigger
        report.sThumbLX = pad.sThumbLX
        report.sThumbLY = pad.sThumbLY
        report.sThumbRX = pad.sThumbRX
        report.sThumbRY = pad.sThumbRY
        # press/release helpers — report bits alone can miss edges on some hosts mid-stick.
        vg_btn = self._vg_shoot_btn(shoot_button)
        if vg_btn is not None:
            try:
                if force_clear_shoot or self.suppress_shoot:
                    self.gamepad.release_button(button=vg_btn)
                elif latch:
                    self.gamepad.press_button(button=vg_btn)
            except Exception:
                pass
        self.gamepad.update()
        return buttons

    def _push_suppressed(self, shoot_button, bursts=12):
        """Burst-clear shoot on the virtual pad (open-loop release)."""
        with self._lock:
            if self.gamepad is None:
                return
            idx, pad = read_pad_state(self.virtual_slots)
            if pad is None:
                # No physical sample — still clear shoot on whatever last report was.
                try:
                    import vgamepad as vg
                    btn_map = {
                        "X": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
                        "A": vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
                        "B": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
                        "Y": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
                        "LB": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
                        "RB": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
                    }
                    vg_btn = btn_map.get(shoot_button, vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
                    for _ in range(bursts):
                        self.gamepad.release_button(button=vg_btn)
                        self.gamepad.update()
                except Exception:
                    pass
                return
            for _ in range(bursts):
                try:
                    self._write_report_locked(pad, shoot_button, force_clear_shoot=True)
                except Exception as e:
                    self.status = "error"
                    self.detail = f"Release burst failed: {e}"[:90]
                    return
            self.status = "mirroring"
            self.detail = f"Mirroring pad #{idx} → ViGEm · shoot suppressed (burst)"
            if steam_running():
                self.detail += " · disable Steam Input if shot stays held"

    def tick(self, shoot_button):
        """Mirror physical → virtual once. Call from the timer thread while wanted."""
        with self._lock:
            if not self._wanted:
                return None, 0
            if self.gamepad is None:
                self._start_locked()
            if self.gamepad is None:
                return None, 0
            idx, pad = read_pad_state(self.virtual_slots)
            if pad is None:
                # Brief XInput miss: keep last sample so ViGEm does not KEYUP mid-jumper.
                now = time.perf_counter()
                if self._miss_since is None:
                    self._miss_since = now
                grace_s = self.LATCH_MISS_GRACE_S if self.latch_shoot else self.MISS_GRACE_S
                grace = (now - self._miss_since) < grace_s
                if grace and self._last_pad is not None:
                    idx, pad = self._last_idx, self._last_pad
                else:
                    self.physical_index = None
                    self.status = "ready"
                    self.detail = "Waiting for Xbox controller"
                    # Only reset after sustained miss — never mid-latched jumper / one-poll glitch.
                    if not grace and not self.latch_shoot:
                        try:
                            self.gamepad.reset()
                            self.gamepad.update()
                        except Exception:
                            pass
                        self._last_pad = None
                        self._last_idx = None
                    return None, 0
            else:
                self._miss_since = None
                self._last_pad = pad
                self._last_idx = idx
            self.physical_index = idx
            try:
                self._write_report_locked(pad, shoot_button)
            except Exception as e:
                self.status = "error"
                self.detail = f"Feeder update failed: {e}"[:90]
                return idx, pad.wButtons
            self.status = "mirroring"
            extra = " · shoot suppressed" if self.suppress_shoot else ""
            if self.latch_shoot and not self.suppress_shoot:
                extra = " · shoot latched" + extra
            rp = " · Remote Play" if remote_play_running() else ""
            st = " · Steam: turn off Steam Input for 2K if release fails" if steam_running() else ""
            self.detail = f"Mirroring pad #{idx} → ViGEm{extra}{rp}{st}"
            # Return raw physical buttons (pre-latch) so the timer can debounce real release.
            return idx, pad.wButtons

    def snapshot(self):
        with self._lock:
            return self.status, self.detail, self.active, hidhide_present()

    def last_physical_pad(self):
        """Latest mirrored physical sample (for stick engagement checks)."""
        with self._lock:
            return self._last_pad


def steam_running():
    if not IS_WIN:
        return False
    for name in process_names().values():
        if name.lower() in ("steam.exe", "steamservice.exe"):
            return True
    return False


# Shared feeder used by Auto-Release and Xbox Macro.
FEEDER = PadFeeder()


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
    t = (text or "").lower()
    return any(h in t for h in GAME_HINTS)


_SHELL_EXES = {
    "explorer.exe", "searchhost.exe", "applicationframehost.exe",
    "shellexperiencehost.exe", "startmenuexperiencehost.exe",
}


def is_shell_window(w):
    return bool(w) and (w.get("exe") or "").lower() in _SHELL_EXES


def is_game_window(w):
    """True for NBA 2K windows. Ignores shell hosts and Explorer folder paths like ...\\NBA2K27."""
    if not w or is_shell_window(w):
        return False
    exe = w.get("exe", "") or ""
    if looks_like_game(exe):
        return True
    title = w.get("title", "") or ""
    # Folder paths in Explorer titles contain "NBA2K27" and must not count as the game.
    if ("\\" in title) or ("/" in title) or title.lower().endswith(".exe"):
        return False
    return looks_like_game(title)

def find_game(choice):
    """Return (window or None, note). choice is "" for auto, an exe name, or "title:<title>"."""
    wins = list_windows()

    def best(ws):
        ws = [w for w in ws if w["rect"][2] >= 200 and w["rect"][3] >= 150] or ws
        return max(ws, key=lambda w: (not w["minimized"], w["rect"][2] * w["rect"][3])) if ws else None

    auto = best([w for w in wins if is_game_window(w)])
    if choice:
        if choice.startswith("title:"):
            hit = best([w for w in wins if w["title"] == choice[6:]])
        else:
            hit = best([w for w in wins if w["exe"].lower() == choice.lower()])
        # Stale / shell picks (explorer.exe) never win over a live NBA 2K window.
        if hit and is_game_window(hit):
            return hit, ""
        if auto is not None:
            return auto, "auto"
        if hit and is_shell_window(hit):
            return None, "auto"  # clear shell pick back to Auto-detect
        return hit, ""
    if auto is not None:
        return auto, ""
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


# --------------------------------------------------------------------------- meter pixel cue (screen capture only — no game memory)
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


def _is_timing_green(b, g, r):
    """Heuristic for 2K-style timing-window greens in a BGR pixel."""
    return g >= 90 and g >= r + 20 and g >= b + 20 and g - max(r, b) >= 15


def capture_client_bgr(hwnd):
    """Return (width, height, BGR bytes) of a window client area via PrintWindow, or None."""
    if not IS_WIN or not hwnd:
        return None
    try:
        left, top, width, height = _rect(hwnd)
    except Exception:
        return None
    if width < 80 or height < 80:
        return None
    hdc = user32.GetDC(hwnd)
    if not hdc:
        return None
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, width, height)
    old = gdi32.SelectObject(mem, bmp)
    ok = user32.PrintWindow(hwnd, mem, 2)  # PW_RENDERFULLCONTENT
    if not ok:
        ok = user32.PrintWindow(hwnd, mem, 0)
    pixels = None
    if ok:
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 24
        bmi.bmiHeader.biCompression = 0
        stride = ((width * 3 + 3) & ~3)
        buf = (ctypes.c_char * (stride * height))()
        if gdi32.GetDIBits(mem, bmp, 0, height, buf, ctypes.byref(bmi), 0):
            # Tight BGR rows (drop stride padding) for simpler sampling.
            raw = buf.raw
            if stride == width * 3:
                pixels = raw
            else:
                rows = [raw[i * stride:i * stride + width * 3] for i in range(height)]
                pixels = b"".join(rows)
    gdi32.SelectObject(mem, old)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(hwnd, hdc)
    if not pixels:
        return None
    return width, height, pixels


def sample_green_ratio(hwnd, rect=None):
    """Fraction of timing-green pixels in a center ROI of the game window. Screen pixels only."""
    cap = capture_client_bgr(hwnd)
    if not cap:
        return 0.0, "capture failed"
    width, height, data = cap
    # Center-ish ROI where shot meters usually sit (fractions of client area).
    x0 = int(width * 0.30)
    x1 = int(width * 0.70)
    y0 = int(height * 0.35)
    y1 = int(height * 0.75)
    step = 3  # subsample for speed
    total = green = 0
    row = width * 3
    for y in range(y0, y1, step):
        off = y * row
        for x in range(x0, x1, step):
            i = off + x * 3
            if i + 2 >= len(data):
                continue
            b, g, r = data[i] & 0xFF, data[i + 1] & 0xFF, data[i + 2] & 0xFF
            total += 1
            if _is_timing_green(b, g, r):
                green += 1
    if total <= 0:
        return 0.0, "empty ROI"
    return green / total, ""


# 2K in-game curved shot meter ROI (client fractions) — NOT the Macro overlay bar.
DEFAULT_METER_ROI = [0.20, 0.45, 0.80, 0.97]


def _is_macro_purple(b, g, r):
    """Macro overlay purple/magenta bar — never treat as 2K meter tip."""
    return r >= 120 and b >= 120 and g <= min(r, b) - 25


def _is_meter_sweet_green(b, g, r):
    """Bright neon sweet-spot on the 2K curved meter (not court grass / Macro zone)."""
    return (
        g >= 130
        and g >= r + 35
        and g >= b + 35
        and (g - max(r, b)) >= 25
        and max(r, g, b) >= 140
    )


def _is_meter_fill_pixel(b, g, r):
    """2K curved-meter fill tip (white/cream/cyan) — never Macro purple."""
    if _is_meter_sweet_green(b, g, r) or _is_timing_green(b, g, r):
        return False
    if _is_macro_purple(b, g, r):
        return False
    bright = max(r, g, b)
    chroma = max(abs(r - g), abs(g - b), abs(r - b))
    # White / silver tip.
    if bright >= 150 and chroma <= 55 and min(r, g, b) >= 100:
        return True
    # Cream / warm-white tip.
    if r >= 150 and g >= 130 and b >= 90 and bright >= 150 and chroma <= 75:
        return True
    # Light cyan / blue-white tips on some 2K themes.
    if g >= 140 and b >= 140 and r >= 90 and bright >= 150 and r <= g + 35:
        return True
    return False


def _is_meter_overshoot_pixel(b, g, r):
    """Amber/red tip past the green window — Late overshoot on the 2K meter.

    White fill often stops at green; the tip past green turns warm. Without this,
    Late grades as Excellent and never nudges −5.
    """
    if _is_meter_sweet_green(b, g, r) or _is_timing_green(b, g, r):
        return False
    if _is_macro_purple(b, g, r):
        return False
    bright = max(r, g, b)
    # Red tip past sweet spot.
    if bright >= 150 and r >= 160 and r >= g + 20 and r >= b + 25:
        return True
    # Amber / gold tip past sweet spot.
    if (
        bright >= 155
        and r >= 150
        and g >= 80
        and g <= 190
        and b <= 110
        and r >= b + 35
        and r >= g - 10
    ):
        return True
    return False


def grade_meter_tip_bgr(width, height, data, roi=None):
    """Grade 2K curved-meter tip vs neon green (not Macro overlay bar).

    tip under green → early (+5); in green → excellent (0); past green → late (−5).
    """
    try:
        x0f, y0f, x1f, y1f = [float(v) for v in (roi or DEFAULT_METER_ROI)[:4]]
    except (TypeError, ValueError):
        x0f, y0f, x1f, y1f = DEFAULT_METER_ROI
    xa, xb = int(width * x0f), int(width * x1f)
    ya, yb = int(height * y0f), int(height * y1f)
    xa, ya = max(0, xa), max(0, ya)
    xb, yb = min(width, max(xa + 16, xb)), min(height, max(ya + 16, yb))
    cols = xb - xa
    if cols < 16 or not data:
        return None, 0.0, "meter: ROI too small"
    # Fine grid — thin curved arcs need dense samples for Late tip past green.
    step_y = max(1, (yb - ya) // 72)
    step_x = max(1, cols // 180)
    row = width * 3
    green_w = [0] * cols
    fill_w = [0] * cols
    for y in range(ya, yb, step_y):
        off = y * row
        for x in range(xa, xb, step_x):
            i = off + x * 3
            if i + 2 >= len(data):
                continue
            b, g, r = data[i] & 0xFF, data[i + 1] & 0xFF, data[i + 2] & 0xFF
            ci = x - xa
            # Neon sweet-spot only — court grass was inflating green to full width.
            if _is_meter_sweet_green(b, g, r):
                green_w[ci] += 1
            elif _is_meter_fill_pixel(b, g, r) or _is_meter_overshoot_pixel(b, g, r):
                fill_w[ci] += 1

    def _smooth(arr):
        out = arr[:]
        for i in range(1, len(arr) - 1):
            out[i] = arr[i - 1] + arr[i] * 2 + arr[i + 1]
        return out

    green_w, fill_w = _smooth(green_w), _smooth(fill_w)
    gmax = max(green_w) if green_w else 0
    fmax = max(fill_w) if fill_w else 0
    if gmax < 2:
        return None, 0.0, "meter: no green window"
    if fmax < 2:
        return None, 0.0, "meter: no fill tip"
    f_thresh = max(2, int(fmax * 0.22))
    f_idxs = [i for i, v in enumerate(fill_w) if v >= f_thresh]
    if not f_idxs:
        return None, 0.0, "meter: weak fill tip"
    tip = f_idxs[-1]  # fill + overshoot advance L→R through / past green

    # Green clusters: pick the one nearest the tip (far-right neon UI was making
    # tip-in-green look Early and keep nudging +5 on perfects).
    g_thresh = max(2, int(gmax * 0.28))
    clusters = []
    i = 0
    while i < cols:
        if green_w[i] < g_thresh:
            i += 1
            continue
        lo = i
        while i < cols and green_w[i] >= g_thresh:
            i += 1
        hi = i - 1
        if hi - lo > int(cols * 0.35):
            continue  # reject court-wide grass bands
        peak_v = max(green_w[lo:hi + 1])
        clusters.append((lo, hi, peak_v))
    if not clusters:
        # Fallback: tight band around global peak.
        peak = max(range(cols), key=lambda j: green_w[j])
        green_lo = green_hi = peak
        while green_lo > 0 and green_w[green_lo - 1] >= g_thresh:
            green_lo -= 1
        while green_hi < cols - 1 and green_w[green_hi + 1] >= g_thresh:
            green_hi += 1
    else:
        def _cluster_dist(c):
            lo, hi, _pv = c
            if tip < lo:
                return lo - tip
            if tip > hi:
                return tip - hi
            return 0  # tip already in this green window

        # Prefer in-window / nearest; break ties toward stronger peak.
        green_lo, green_hi, _ = min(clusters, key=lambda c: (_cluster_dist(c), -c[2]))
    if green_hi - green_lo < 4:
        mid = (green_lo + green_hi) // 2
        green_lo = max(0, mid - 4)
        green_hi = min(cols - 1, mid + 4)

    span = max(8, green_hi - green_lo)
    # Tip pixels in the sweet spot are often neon-green (not white), so white fill
    # stops just short of green_lo — still counts as in-green Excellent (0 nudge).
    reach_pad = max(6, int(span * 0.55), int(cols * 0.02))
    late_pad = max(1, int(span * 0.05))
    # Past green → Late −5 (overshoot).
    if tip > green_hi + late_pad:
        dist = (tip - green_hi) / float(cols)
        conf = min(0.95, 0.58 + dist * 0.9)
        return (
            "late",
            conf,
            f"(meter:tip={tip}>{green_hi} green={green_lo}-{green_hi})",
        )
    # In / reached green → Excellent 0 (never +5).
    if tip >= green_lo - reach_pad:
        return (
            "excellent",
            0.92,
            f"(meter:tip={tip} green={green_lo}-{green_hi})",
        )
    # Still short of green → Early +5.
    dist = (green_lo - tip) / float(cols)
    conf = min(0.95, 0.58 + dist * 0.9)
    return (
        "early",
        conf,
        f"(meter:tip={tip}<{green_lo} green={green_lo}-{green_hi})",
    )


def grade_meter_tip(hwnd, roi=None):
    """Grade release from curved-meter tip vs green window. PrintWindow pixels only."""
    cap = capture_client_bgr(hwnd)
    if not cap:
        return None, 0.0, "meter: capture failed"
    width, height, data = cap
    return grade_meter_tip_bgr(width, height, data, roi=roi)


class MeterCue:
    """Optional on-screen meter watch (pixels only). Samples on a side thread so the
    open-loop timer is never blocked by PrintWindow. No process memory."""

    def __init__(self):
        self.baseline = -1.0
        self.hits = 0
        self.detail = "meter idle"
        self._lock = threading.Lock()
        self._ratio = 0.0
        self._err = ""
        self._armed = False
        self._want = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="meter-cue")
        self._thread.start()

    def reset(self):
        with self._lock:
            self.baseline = -1.0
            self.hits = 0
            self.detail = "meter armed"
            self._armed = True
            self._want = True

    def stop_watch(self):
        with self._lock:
            self._want = False

    def _loop(self):
        while True:
            with self._lock:
                want = self._want
                hwnd = GAME_TARGET.get("hwnd")
            if not want or not hwnd:
                time.sleep(0.05)
                continue
            t0 = time.perf_counter()
            ratio, err = sample_green_ratio(hwnd)
            with self._lock:
                self._ratio, self._err = ratio, err
                if not self._armed:
                    pass
                elif err:
                    self.detail = err
                elif self.baseline < 0:
                    self.baseline = ratio
                    self.detail = f"baseline {ratio:.3f}"
                else:
                    thresh = max(self.baseline + 0.012, 0.010)
                    if ratio >= thresh:
                        self.hits += 1
                    else:
                        self.hits = max(0, self.hits - 1)
                    self.detail = f"green={ratio:.3f} base={self.baseline:.3f} hits={self.hits}"
            # ~30 Hz max — never starve the timer thread.
            time.sleep(max(0.01, 0.033 - (time.perf_counter() - t0)))

    def poll(self, now=None):
        """Non-blocking: True when timing-green rose vs baseline for two samples."""
        with self._lock:
            self._want = True
            if self._err and self.baseline < 0:
                self.detail = self._err
            return self._armed and self.hits >= 2 and not self._err


# --------------------------------------------------------------------------- timing-flash OCR (screen capture only — feedback, never the release cue)
GRADE_LABELS = {
    "early": "Early",
    "slightly_early": "Slightly early",
    "excellent": "Excellent",
    "slightly_late": "Slightly late",
    "late": "Late",
}
# Direct hold nudge (seconds) from OCR grade. Early → LONGER hold; Late → SHORTER.
# Do not route through (actual−target) err / −err — that double-negation inverted the dial.
GRADE_NUDGE_S = {
    "early": 0.005,
    "slightly_early": 0.005,
    "excellent": 0.0,
    "slightly_late": -0.005,
    "late": -0.005,
}
# Learn floors — Word = OCR text only; Meter = tip vs green. Hue never sets direction.
OCR_METER_LEARN_MIN = 0.50  # curved-meter tip vs green after release
OCR_TEXT_LEARN_MIN = 0.35   # WinRT mid-conf Late/Early still learnable
OCR_AGREE_LEARN_MIN = 0.35  # text + flash presence together
# Tip freezes at release then fades — sample this long; last good tip wins (no mid-fill bounce).
METER_LEARN_WINDOW_S = 0.38


def _grade_family(grade):
    """Collapse slightly_* into early/late/excellent for agreement checks."""
    if not grade:
        return None
    if grade in ("early", "slightly_early"):
        return "early"
    if grade in ("late", "slightly_late"):
        return "late"
    if grade == "excellent":
        return "excellent"
    return grade


def fuse_timing_grade(text_hit, color_hit):
    """Merge OCR text + flash presence. Returns (grade, conf, text, source).

    Direction comes from OCR text only. Flash hue (red/yellow/gray) never invents
    Early/Late — Late yellow was mis-mapped Early (+5) in older builds.
    """
    tg, tc, tt = text_hit if text_hit else (None, 0.0, "")
    _cg, cc, ct = color_hit if color_hit else (None, 0.0, "")
    flash_ct = (ct or "").startswith("(flash:")
    flash_present = flash_ct and cc >= 0.30
    if tg and _grade_family(tg) in ("early", "late", "excellent"):
        if flash_present and _grade_family(tg) in ("early", "late"):
            conf = min(0.95, max(tc, cc) + 0.08)
            return tg, conf, f"{tt}+{ct}", "agree"
        if tc >= OCR_TEXT_LEARN_MIN:
            return tg, tc, tt, "text"
        if flash_present and tc >= 0.28:
            return tg, max(tc, cc or 0.0), f"{tt}+{ct}", "text"
        return tg, tc, tt, "text-weak"
    # Hue alone: no grade.
    return None, 0.0, (ct if flash_present else ""), "hue-blocked" if flash_present else "none"


def fuse_learn_grade(meter_hit, word_hit):
    """ONE Learn fuse: meter tip + OCR text. Returns (grade, conf, text, source).

    Hard rules (no dial without a real fused grade):
    - Excellent (meter in-green OR Word Excellent/Perfect) → Excellent → 0 nudge.
    - Late: meter tip-past OR Word Late → Late → −5 (Word Late overrides false meter Early).
    - Early: Word Early confirms; meter Early alone does NOT nudge (false Early flood).
    - Hue never invents Early/Late.
    """
    mg, mc, mt = meter_hit if meter_hit else (None, 0.0, "")
    wg, wc, wt = word_hit if word_hit else (None, 0.0, "")
    mf, wf = _grade_family(mg), _grade_family(wg)
    word_txt = wt if wt and not str(wt).startswith("(") else ""

    # Excellent first — never nudge green/perfect (Word or tip-in-green).
    if mf == "excellent" or wf == "excellent":
        detail = mt if mf == "excellent" else (word_txt or "Excellent")
        if mf == "excellent" and word_txt:
            detail = f"{word_txt}+{mt}"
        return "excellent", max(float(mc or 0), float(wc or 0), 0.90), detail, (
            "meter-green" if mf == "excellent" else "word-excellent"
        )

    # Late: tip past green, or Word Late (overrides false meter Early on Late shots).
    if mf == "late" or wf == "late":
        if mf == "late" and wf == "late":
            conf = min(0.95, max(float(mc or 0), float(wc or 0)) + 0.06)
            detail = f"{word_txt}+{mt}" if word_txt else mt
            return "late", conf, detail or mt, "fuse-agree"
        if wf == "late":
            # Word Late wins over meter Early — kill Early-on-Late dial rise.
            return "late", float(wc or 0), word_txt or "Late", "word-late"
        return "late", float(mc or 0), mt, "meter-late"

    # Early: require Word Early confirm. Meter Early alone is the false +5 flood — refuse.
    if wf == "early":
        if mf == "early":
            conf = min(0.95, max(float(mc or 0), float(wc or 0)) + 0.06)
            detail = f"{word_txt}+{mt}" if mt else word_txt
            return "early", conf, detail or word_txt, "fuse-agree"
        return "early", float(wc or 0), word_txt or "Early", "word-early"
    if mf == "early":
        return None, 0.0, f"learn: refuse meter-Early alone (need Word Early) {mt}", "refuse-early"

    why = mt or wt or ""
    return None, 0.0, why, "none"


def crop_bgr_roi(width, height, data, roi):
    """Crop tight BGR bytes to an ROI given as client fractions [x0,y0,x1,y1]."""
    x0, y0, x1, y1 = _clean_ocr_roi(roi)
    xa, xb = int(width * x0), int(width * x1)
    ya, yb = int(height * y0), int(height * y1)
    xa, ya = max(0, xa), max(0, ya)
    xb, yb = min(width, max(xa + 8, xb)), min(height, max(ya + 8, yb))
    row = width * 3
    out = bytearray()
    for y in range(ya, yb):
        off = y * row + xa * 3
        out.extend(data[off:off + (xb - xa) * 3])
    return xb - xa, yb - ya, bytes(out)


def crop_flash_core(width, height, bgr):
    """Keep a tight center band of an OCR crop — timing glyphs, not gray UI/jersey.

    Returns (cw, ch, bytes). Falls back to the input crop if too small.
    """
    if width < 24 or height < 16 or not bgr:
        return width, height, bgr
    # Narrow center: gray court/UI chrome was flooding Excellent at 90%.
    x0, x1 = int(width * 0.18), int(width * 0.82)
    y0, y1 = int(height * 0.08), int(height * 0.72)
    x0, y0 = max(0, x0), max(0, y0)
    x1, y1 = min(width, max(x0 + 12, x1)), min(height, max(y0 + 10, y1))
    row = width * 3
    out = bytearray()
    for y in range(y0, y1):
        off = y * row + x0 * 3
        out.extend(bgr[off:off + (x1 - x0) * 3])
    cw, ch = x1 - x0, y1 - y0
    if cw < 16 or ch < 10 or len(out) < cw * ch * 3:
        return width, height, bgr
    return cw, ch, bytes(out)


def bgr_to_bmp24(width, height, bgr):
    """Encode top-down 24-bit BMP (no Pillow) for Windows.Media.Ocr."""
    row = width * 3
    stride = (row + 3) & ~3
    pixels = bytearray(stride * height)
    for y in range(height):
        src = y * row
        dst = y * stride
        pixels[dst:dst + row] = bgr[src:src + row]
    dib = 40 + len(pixels)
    header = struct.pack(
        "<2sIHHIIiiHHIIiiII",
        b"BM", 14 + dib, 0, 0, 14 + 40,
        40, width, -height, 1, 24, 0, len(pixels), 0, 0, 0, 0,
    )
    return header + pixels


def contrast_flash_bgr(width, height, bgr, threshold=130):
    """Force bright flash pixels to white on black — helps WinRT read yellow Late/Early."""
    out = bytearray(len(bgr))
    for i in range(0, len(bgr), 3):
        b, g, r = bgr[i] & 0xFF, bgr[i + 1] & 0xFF, bgr[i + 2] & 0xFF
        if max(r, g, b) >= threshold:
            out[i:i + 3] = b"\xff\xff\xff"
        else:
            out[i:i + 3] = b"\x00\x00\x00"
    return bytes(out)


def invert_bgr(bgr):
    """Invert BGR bytes (yellow-on-dark → dark-on-light for WinRT)."""
    out = bytearray(len(bgr))
    for i, v in enumerate(bgr):
        out[i] = 255 - (v & 0xFF)
    return bytes(out)


def upscale_bgr(width, height, bgr, scale=2):
    """Nearest-neighbor upscale (no Pillow) so OCR sees larger glyphs."""
    scale = max(2, int(scale))
    ow, oh = width * scale, height * scale
    out = bytearray(ow * oh * 3)
    row = width * 3
    for y in range(height):
        for x in range(width):
            i = y * row + x * 3
            pix = bgr[i:i + 3]
            for dy in range(scale):
                base = ((y * scale + dy) * ow + x * scale) * 3
                for dx in range(scale):
                    o = base + dx * 3
                    out[o:o + 3] = pix
    return ow, oh, bytes(out)


def ocr_timing_text(width, height, bgr):
    """Run WinRT OCR on raw + contrast/upscale/invert variants; best (text, grade, conf)."""
    if not _winrt_ocr_available() or width < 8 or height < 8:
        return "", None, 0.0
    variants = [(width, height, bgr)]
    try:
        c130 = contrast_flash_bgr(width, height, bgr, 130)
        c155 = contrast_flash_bgr(width, height, bgr, 155)
        variants.append((width, height, c130))
        variants.append((width, height, c155))
        variants.append((width, height, invert_bgr(c130)))
        uw, uh, ub = upscale_bgr(width, height, c130, 2)
        variants.append((uw, uh, ub))
        uw3, uh3, ub3 = upscale_bgr(width, height, c130, 3)
        variants.append((uw3, uh3, ub3))
    except Exception:
        pass
    best_text, best_grade, best_conf = "", None, 0.0
    for w, h, pix in variants:
        try:
            text = winrt_ocr_bmp_sync(bgr_to_bmp24(w, h, pix))
        except Exception:
            continue
        if text and not best_text:
            best_text = text  # keep raw even when ungraded (debug)
        grade, conf = parse_timing_grade(text)
        if grade and conf > best_conf:
            best_text, best_grade, best_conf = text, grade, conf
            if conf >= 0.80:
                break
    return best_text, best_grade, best_conf


def parse_timing_grade(text):
    """Map OCR text → (grade_key, confidence) or (None, 0). Never from hue."""
    if not text:
        return None, 0.0
    raw = text.strip()
    t = re.sub(r"[^a-z0-9 ]+", " ", raw.lower())
    t = re.sub(r"\s+", " ", t).strip()
    # Common OCR slips on 2K flash fonts (Late is the usual miss).
    t = (
        t.replace("earlh", "early").replace("eariy", "early").replace("eariy", "early")
         .replace("excelent", "excellent").replace("exceilent", "excellent")
         .replace("excell ent", "excellent").replace("excellel", "excellent")
         .replace("sljghtly", "slightly").replace("slightiy", "slightly")
         .replace("1ate", "late").replace("iate", "late").replace("l ate", "late")
         .replace("lote", "late").replace("Iate", "late").replace("lat e", "late")
         .replace("latte", "late").replace("latc", "late")
    )
    compact = t.replace(" ", "")
    if "slightly" in t and "early" in t:
        return "slightly_early", 0.88
    if "slightly" in t and "late" in t:
        return "slightly_late", 0.88
    if "excellent" in t or "perfect" in t or compact.startswith("excell"):
        return "excellent", 0.92 if "excellent" in compact or "perfect" in compact else 0.80
    if re.search(r"\bearly\b", t):
        return "early", 0.82
    if re.search(r"\blate\b", t):
        return "late", 0.82
    if "excell" in compact:
        return "excellent", 0.75
    if "early" in t or re.search(r"\bear+l", t) or "earl" in compact:
        return "early", 0.62 if "early" in t or "earl" in compact else 0.45
    # Late: word, trailing, or OCR "iate"/"l4te" style slips already normalized.
    if "late" in compact or re.search(r"\blat+e?\b", t) or compact.endswith("late"):
        return "late", 0.62 if "late" in compact else 0.45
    return None, 0.0


def color_grade_flash(width, height, bgr):
    """Detect 2K timing-flash hue. Returns (None, conf, hue) — never invents Early/Late.

    Red / yellow / gray flashes all count as “flash present” for text agreement.
    Hue alone must NOT map to Early/Late: Late yellow/gray was mis-graded Early and
    raised the dial (+5). Learn Word direction comes from OCR text only.
    Never Excellent-by-color.
    """
    if width < 8 or height < 8 or not bgr:
        return None, 0.0, ""
    step = max(1, min(width, height) // 48)
    yellow = red = gray = total = 0
    row = width * 3
    for y in range(0, height, step):
        off = y * row
        for x in range(0, width, step):
            i = off + x * 3
            if i + 2 >= len(bgr):
                continue
            b, g, r = bgr[i] & 0xFF, bgr[i + 1] & 0xFF, bgr[i + 2] & 0xFF
            bright = max(r, g, b)
            if bright < 140:
                continue
            total += 1
            chroma = max(abs(r - g), abs(g - b), abs(r - b))
            # Pure / dominant red flash pixels.
            if r >= 180 and g <= 95 and b <= 110 and r >= g + 70 and bright >= 175:
                red += 1
            # Yellow / gold / amber / warm orange flash pixels.
            elif (
                r >= 120 and g >= 65 and b <= 165
                and r >= b + 10 and g >= b + 2
                and r + g >= 200
                and g >= 50
            ):
                yellow += 1
            # Bright gray / silver / white flash glyphs.
            elif chroma <= 32 and bright >= 175:
                gray += 1
            else:
                total -= 1
                continue
    if total < 5:
        return None, 0.0, ""
    hue_votes = {"red": red, "yellow": yellow, "gray": gray}
    hue = max(hue_votes, key=hue_votes.get)
    votes = hue_votes[hue]
    if votes < 3:
        return None, 0.0, ""
    share = votes / max(total, 1)
    if share < 0.22:
        return None, 0.0, ""
    conf = min(0.92, 0.32 + share * 0.72)
    # Grade is always None — direction is OCR text (or meter tip), never hue.
    return None, conf, hue


def _winrt_ocr_available():
    try:
        from winrt.windows.media.ocr import OcrEngine  # noqa: F401
        return True
    except Exception:
        return False


async def _winrt_ocr_bmp(bmp_bytes):
    """Recognize text in a BMP via Windows.Media.Ocr. Returns raw text or ''."""
    from winrt.system import Array, UInt8
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    eng = OcrEngine.try_create_from_user_profile_languages()
    if eng is None:
        return ""
    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    writer.write_bytes(Array(UInt8, bmp_bytes))
    await writer.store_async()
    await writer.flush_async()
    writer.detach_stream()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    soft = await decoder.get_software_bitmap_async()
    result = await eng.recognize_async(soft)
    return (result.text or "").strip()


def winrt_ocr_bmp_sync(bmp_bytes):
    """Sync wrapper — runs a private event loop (OCR worker thread only)."""
    try:
        return asyncio.run(_winrt_ocr_bmp(bmp_bytes))
    except Exception as exc:
        debug_log(f"OCR winrt error: {type(exc).__name__}: {exc}")
        return ""


class TimingFlashOCR:
    """Post-release grade Learn. Never triggers release.

    ONE Learn ON: fuse meter tip + OCR text each shot.
    Prefer tip for Early/Late; Word confirms; tip-in-green → Excellent 0; hue never invents.
    """

    def __init__(self):
        self.detail = "ocr idle"
        self.last_grade = None
        self.last_label = ""
        self.last_conf = 0.0
        self.last_text = ""
        self.backend = "winrt" if _winrt_ocr_available() else "color"
        self._lock = threading.Lock()
        self._gen = 0
        self._want = False
        self._events = None
        self._roi = list(DEFAULT_CONFIG["ocr_roi"])
        self._learn_on = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="timing-ocr")
        self._thread.start()

    def arm(self, events, roi=None, learn_word=False, learn_meter=False, learn_on=None):
        """Arm one fused Learn sample after Auto-Release."""
        on = bool(learn_on) if learn_on is not None else bool(learn_word or learn_meter)
        with self._lock:
            self._gen += 1
            self._want = True
            self._events = events
            self._learn_on = on
            if roi is not None:
                self._roi = _clean_ocr_roi(roi)
            self.detail = "learn armed (fuse meter+word)" if on else "learn armed (off)"
            gen = self._gen
        debug_log(
            f"OCR arm learn={'ON' if on else 'off'} fuse=meter+word "
            f"meter_window={METER_LEARN_WINDOW_S:.2f}s"
        )
        return gen

    def stop(self):
        with self._lock:
            self._want = False

    def _emit(self, events, grade, conf, text, still):
        if not still:
            return
        if grade:
            self.last_grade = grade
            self.last_label = GRADE_LABELS.get(grade, grade)
            self.last_conf = conf
            self.last_text = text
            self.detail = f"ocr {self.last_label} {conf:.0%} {text}"
            debug_log(self.detail)
            try:
                events.put(("ocr_grade", (grade, conf, text)))
            except Exception:
                pass
        else:
            self.detail = text or "ocr: no grade"
            debug_log(self.detail)
            try:
                events.put(("ocr_grade", (None, 0.0, self.detail)))
            except Exception:
                pass

    @staticmethod
    def _meter_tip_col(detail):
        """Parse tip=N from (meter:tip=…) detail for farthest-tip settle."""
        m = re.search(r"tip=(\d+)", detail or "")
        return int(m.group(1)) if m else -1

    def _sample_meter(self, gen):
        """2K curved-meter tip vs green (not Macro bar).

        Settle rules: farthest tip wins so Late sticks; Early may upgrade to Excellent
        when tip reaches green (perfect must be 0 nudge, never keep mid-fill +5).
        """
        last_good = (None, 0.0, "")
        best_tip = -1
        deadline = time.perf_counter() + METER_LEARN_WINDOW_S
        while time.perf_counter() < deadline:
            with self._lock:
                if not self._want or self._gen != gen:
                    return last_good if last_good[0] else (None, 0.0, "")
                hwnd = GAME_TARGET.get("hwnd")
            if not hwnd:
                self.detail = "meter: no game window"
                time.sleep(0.025)
                continue
            g, c, d = grade_meter_tip(hwnd)
            if g:
                tip = self._meter_tip_col(d)
                take = False
                if tip > best_tip:
                    take = True
                elif tip >= best_tip - 3 and g == "excellent" and last_good[0] == "early":
                    # Tip reached green after an Early mid-fill sample → 0 nudge.
                    take = True
                elif tip >= best_tip and g == "late":
                    take = True
                if take:
                    best_tip = max(best_tip, tip)
                    last_good = (g, c, d)
                self.detail = f"meter {GRADE_LABELS.get(g, g)} {c:.0%} {d}"
                debug_log(self.detail)
            else:
                self.detail = d or "meter: scanning tip…"
                if last_good[0] and ("no green" in (d or "") or "no fill" in (d or "")):
                    break
            time.sleep(0.025)
        if last_good[0]:
            debug_log(
                f"learn meter settle: {GRADE_LABELS.get(last_good[0], last_good[0])} "
                f"{last_good[1]:.0%} {last_good[2]}"
            )
        return last_good

    def _sample_word(self, gen, roi):
        """OCR Early/Late/Excellent text. Flash hue = presence only, never direction."""
        best_text = (None, 0.0, "")
        best_flash = (None, 0.0, "")
        raw_seen = ""
        deadline = time.perf_counter() + 1.40
        while time.perf_counter() < deadline:
            with self._lock:
                if not self._want or self._gen != gen:
                    return None, 0.0, ""
                hwnd = GAME_TARGET.get("hwnd")
                roi = list(self._roi)
            if not hwnd:
                self.detail = "word: no game window"
                time.sleep(0.06)
                continue
            cap = capture_client_bgr(hwnd)
            if not cap:
                self.detail = "word: capture failed"
                time.sleep(0.06)
                continue
            width, height, data = cap
            cw, ch, crop = crop_bgr_roi(width, height, data, roi)
            if cw < 16 or ch < 12:
                self.detail = "word: ROI too small"
                time.sleep(0.06)
                continue
            fw, fh, flash = crop_flash_core(cw, ch, crop)
            _cg, c_conf, c_name = color_grade_flash(fw, fh, flash)
            if not c_name:
                _cg, c_conf, c_name = color_grade_flash(cw, ch, crop)
            if c_name and c_conf > best_flash[1]:
                best_flash = (None, c_conf, f"(flash:{c_name})")
                self.detail = f"word flash:{c_name} {c_conf:.0%} (hue≠grade)"
                debug_log(self.detail)
            text, grade, conf = "", None, 0.0
            if self.backend == "winrt":
                try:
                    # Full crop first (Late glyphs often clipped by flash-core).
                    text, grade, conf = ocr_timing_text(cw, ch, crop)
                    if text:
                        raw_seen = text
                    if not grade or conf < 0.70:
                        t2, g2, c2 = ocr_timing_text(fw, fh, flash)
                        if t2 and (not raw_seen or len(t2) > len(raw_seen)):
                            raw_seen = t2
                        if g2 and c2 > conf:
                            text, grade, conf = t2, g2, c2
                except Exception as exc:
                    text, grade, conf = "", None, 0.0
                    self.detail = f"word OCR error: {type(exc).__name__}"
                    debug_log(self.detail)
            if text and not grade:
                debug_log(f"word OCR raw={text!r} (ungraded)")
            if grade is not None and text and conf > best_text[1]:
                best_text = (grade, conf, text)
                self.detail = (
                    f"word {GRADE_LABELS.get(grade, grade)} "
                    f"{conf:.0%} text={text!r}"
                )
                debug_log(self.detail)
                if conf >= 0.78:
                    break
                if conf >= 0.50 and best_flash[2]:
                    break
            # Keep polling while flash is up — Late text often lands a beat later.
            time.sleep(0.05 if best_flash[2] else 0.07)
        grade, conf, text, src = fuse_timing_grade(best_text, best_flash)
        if grade:
            debug_log(f"learn word fuse src={src} grade={grade} conf={conf:.0%}")
            return grade, conf, text if text else best_text[2]
        why = self.detail or "word: no Early/Late text"
        if best_flash[2] and not best_text[0]:
            why = f"word: hue-only blocked {best_flash[2]} raw={raw_seen!r}"
            debug_log(why)
        return None, 0.0, why

    def _loop(self):
        while True:
            with self._lock:
                want, gen, events = self._want, self._gen, self._events
                learn_on = self._learn_on
                roi = list(self._roi)
            if not want or events is None:
                time.sleep(0.05)
                continue
            best = (None, 0.0, "")
            if learn_on:
                # ONE Learn: always sample tip + word, then fuse (prefer tip).
                meter = self._sample_meter(gen)
                word = self._sample_word(gen, roi)
                grade, conf, text, src = fuse_learn_grade(meter, word)
                debug_log(
                    f"learn fuse src={src} grade={grade} conf={conf:.0%} "
                    f"meter={meter[0]} word={word[0]}"
                )
                if grade:
                    best = (grade, conf, text)
                else:
                    best = (None, 0.0, text or "learn: no tip/text")
            with self._lock:
                still = self._want and self._gen == gen
                self._want = False
            if still and best[0]:
                self._emit(events, best[0], best[1], best[2], True)
            elif still:
                self._emit(events, None, 0.0, best[2] or "learn: nothing armed", True)


class AdaptiveLearner:
    """Nudge base release from HUD early/late (and meter-vs-timer). Optional; no game memory."""

    def __init__(self):
        self.note = ""
        self.shots = 0
        self._shot_id = 0
        self._learned_shot = -1

    def begin_shot(self):
        """Call once per Auto-Release cue — enables one-learn-per-shot debounce."""
        self._shot_id += 1

    def _apply_step(self, settings, cfg, err, source):
        """Shared safe nudge: ±12 ms/shot max, floor 0.20s, Custom archetype."""
        if abs(err) < 0.008:
            self.note = f"learn: on time ({err * 1000:+.0f} ms, {source})"
            return False
        step = max(-0.012, min(0.012, -err * 0.30))
        if abs(step) < 0.001:
            return False
        old = settings.release
        settings.release = round(min(2.0, max(0.20, settings.release + step)), 3)
        settings.archetype = "custom"
        cfg["release"] = settings.release
        cfg["archetype"] = "custom"
        settings.sync_target()
        self.shots += 1
        self.note = (
            f"learn #{self.shots}: {old:.3f}→{settings.release:.3f}s "
            f"({err * 1000:+.0f} ms {source})"
        )
        debug_log(self.note)
        return True

    def observe(self, settings, cfg, actual_s, source="hud"):
        """actual_s = hold duration when shoot cleared. Positive (actual-target) = late.

        Never runs unless Adaptive Learn is explicitly ON. Never learns from our own
        auto timer/meter cues (that was collapsing the big number toward 0.05s).
        """
        if not getattr(settings, "adaptive_learn", False):
            return False
        # Grade Learn owns the dial — Adaptive must not subtract against grades.
        if getattr(settings, "wants_grade_learn", lambda: False)():
            self.note = "learn: idle (Learn Word/Meter ON — Adaptive disabled)"
            return False
        if getattr(settings, "learn_word", False) or getattr(settings, "learn_meter", False):
            self.note = "learn: idle (Learn Word/Meter ON — Adaptive disabled)"
            return False
        src = (source or "hud").lower()
        # Auto cues fire at the target by design — noise must not move the dial.
        if src in ("timer", "timer-fallback", "meter", "timer-late") or src.endswith("timer"):
            self.note = "learn: idle (auto cue — release unchanged)"
            return False
        # Ignore huge manual holds when Auto was on but never fired.
        if src == "manual" and settings.wants_auto() and actual_s > settings.target_s + 0.25:
            self.note = "learn: skipped (auto expected; manual hold too long)"
            return False
        return self._apply_step(settings, cfg, actual_s - settings.target_s, source)

    def observe_grade(self, settings, cfg, grade, confidence=0.0, text=""):
        """ONE Learn nudge. Early +5 / Excellent 0 / Late −5. Late NEVER increases dial."""
        if not getattr(settings, "wants_grade_learn", lambda: False)():
            if not (
                getattr(settings, "ocr_learn", False)
                or getattr(settings, "learn_word", False)
                or getattr(settings, "learn_meter", False)
            ):
                return False
        if self._learned_shot == self._shot_id:
            self.note = "learn: debounce (one per shot)"
            debug_log(self.note)
            return False

        raw = (text or "").strip()
        raw_l = raw.lower()
        is_meter = "(meter:" in raw_l
        kind = "fuse" if ("+" in raw and is_meter) else ("meter" if is_meter else "word")

        # Hue-only never invents direction.
        if not is_meter and (not raw or raw.startswith("(flash:")):
            self.note = f"learn: hue-only blocked — need tip or Early/Late text ({raw or 'empty'})"
            debug_log(self.note)
            return False

        fam = _grade_family(grade)
        grade_was_late = grade in ("late", "slightly_late") or fam == "late"
        grade_was_excellent = grade == "excellent" or fam == "excellent"
        # Meter tip detail: tip past ⇒ Late; tip in green ⇒ Excellent.
        # Never let tip< override an explicit Late/Excellent grade.
        if is_meter:
            if re.search(r"tip=\d+\s*>", raw_l) or re.search(r"tip>\d+", raw_l):
                fam = "late"
            elif (re.search(r"tip=\d+\s+green=", raw_l) or "in-green" in raw_l) and not grade_was_late:
                fam = "excellent"
            elif re.search(r"tip=\d+\s*<", raw_l) and not grade_was_late and not grade_was_excellent:
                fam = "early"
        # OCR words (never hue tags).
        word_part = re.sub(r"\([^)]*\)", " ", raw_l)
        if re.search(r"\blate\b", word_part) or "slightly late" in word_part:
            fam = "late"
            grade_was_late = True
        elif "excellent" in word_part or "perfect" in word_part:
            if not grade_was_late:
                fam = "excellent"
                grade_was_excellent = True
        elif re.search(r"\bearly\b", word_part) or "slightly early" in word_part:
            if not grade_was_late and not grade_was_excellent:
                fam = "early"

        # Sacred keys — never flip Late→+5 or Excellent→nudge.
        if grade_was_late:
            fam = "late"
        elif grade_was_excellent:
            fam = "excellent"

        if fam not in ("early", "late", "excellent"):
            self.note = f"learn: no grade ({raw!r})"
            debug_log(self.note)
            return False

        # Kill meter-Early alone (false +5 on Late/Excellent). Need Word Early.
        if fam == "early" and is_meter and not re.search(r"\bearly\b", word_part):
            self.note = (
                f"learn: refuse meter-Early alone (need Word Early) [{confidence:.0%}] {raw}"
            )
            debug_log(self.note)
            return False

        need = OCR_METER_LEARN_MIN if (is_meter and fam == "late") else OCR_TEXT_LEARN_MIN
        if fam == "early":
            need = OCR_TEXT_LEARN_MIN  # Early always needs Word-confirm path
        if confidence < need and fam != "excellent":
            self.note = (
                f"learn: low conf {confidence:.0%} ({fam}) — need ≥{need:.0%}"
            )
            debug_log(self.note)
            return False

        self._learned_shot = self._shot_id

        # HARD SIGN LOCK
        # Excellent → delta MUST be 0 (never +/−).
        if fam == "excellent" or grade_was_excellent:
            self.note = f"learn: Excellent → 0 ms ({confidence:.0%}) [HARD-BLOCK no nudge]"
            debug_log(self.note)
            return False
        # Late → −5 only (never +). Early → +5 only after Word confirm above.
        if fam == "late" or grade_was_late:
            step, label = -0.005, "Late"
        elif fam == "early":
            step, label = 0.005, "Early"
        else:
            self.note = f"learn: refuse unknown fam {fam}"
            debug_log(self.note)
            return False
        if label == "Late" and step >= 0:
            debug_log("learn HARD-BLOCK: Late forced to -5 (blocked +)")
            step = -0.005

        old = settings.release
        new_release = round(min(2.0, max(0.20, settings.release + step)), 3)
        # Final hard-block: Late must decrease (or stay at floor); never increase.
        if label == "Late" and new_release > old:
            debug_log(f"learn HARD-BLOCK: Late refused dial rise {old:.3f}→{new_release:.3f}")
            new_release = round(max(0.20, old - 0.005), 3)
            step = -0.005
        # Final hard-block: Excellent already returned; Early is the only + path.

        settings.release = new_release
        settings.archetype = "custom"
        cfg["release"] = settings.release
        cfg["archetype"] = "custom"
        settings.sync_target()
        self.shots += 1
        self.note = (
            f"learn: {label} → {step * 1000:+.0f} ms "
            f"#{self.shots} {old:.3f}→{settings.release:.3f}s [{kind} {confidence:.0%}]"
        )
        debug_log(self.note)
        return True


METER_CUE = MeterCue()
TIMING_OCR = TimingFlashOCR()
LEARNER = AdaptiveLearner()


# --------------------------------------------------------------------------- timing thread
class Settings:
    def __init__(self, cfg):
        self.release = cfg["release"]
        self.animation_speed = cfg.get("animation_speed", 1.0)
        self.offset_ms = cfg["offset_ms"]
        self.button = cfg["button"]
        self.sound = cfg["sound"]
        self.flash = cfg["flash"]
        self.hold_ms = cfg.get("hold_ms", 120)
        self.enabled = cfg.get("enabled", True)
        self.archetype = cfg.get("archetype", "custom")
        self.auto_release = cfg.get("auto_release", False)
        self.xbox_macro = cfg.get("xbox_macro", False)
        self.keyboard_shoot = cfg.get("keyboard_shoot", "X")
        self.cue_mode = cfg.get("cue_mode", "timer")
        self.adaptive_learn = bool(cfg.get("adaptive_learn", False))
        self.ocr_learn = bool(
            cfg.get("ocr_learn", False)
            or cfg.get("learn_word", False)
            or cfg.get("learn_meter", False)
        )
        self.learn_word = self.ocr_learn  # legacy mirrors — ONE Learn
        self.learn_meter = self.ocr_learn
        self.ocr_roi = _clean_ocr_roi(cfg.get("ocr_roi"))
        try:
            self.motion_extra_ms = int(min(400, max(0, int(cfg.get("motion_extra_ms", 140)))))
        except (TypeError, ValueError):
            self.motion_extra_ms = 140
        self.contested_hold = bool(cfg.get("contested_hold", False))
        self.sync_target()
        self.sync_feeder()

    def sync_target(self):
        """Recompute the live cue target from release × animation speed."""
        self.target_s = effective_release(self.release, self.animation_speed)

    def wants_grade_learn(self):
        """True when ONE Learn (fused Word+Meter) should arm after Auto-Release."""
        return bool(self.ocr_learn or self.learn_word or self.learn_meter)

    def wants_auto(self):
        """True when either full-panel Auto-Release or Xbox Macro should fire at cue."""
        return bool(self.auto_release or self.xbox_macro)

    def motion_bonus_s(self, motion_hold):
        """Extra seconds for contested / run / step-jump open-loop cue (standing unchanged)."""
        if not self.wants_auto():
            return 0.0
        if motion_hold or self.contested_hold:
            return max(0, self.motion_extra_ms) / 1000.0
        return 0.0

    def uses_meter_cue(self):
        return self.cue_mode in ("meter", "both")

    def uses_timer_cue(self):
        return self.cue_mode in ("timer", "both")

    def sync_feeder(self):
        FEEDER.set_wanted(self.wants_auto())


class Timer(threading.Thread):
    """Polls the controller and HOME key about every 1 ms. Fires the cue at press + target."""

    def __init__(self, s):
        super().__init__(daemon=True)
        self.s, self.events, self.running = s, queue.Queue(), True

    def _fire_cue(self, t0, now, source):
        """Shared cue path for timer / meter. Returns (fired, auto_done)."""
        METER_CUE.stop_watch()  # never let capture steal cycles after cue
        if self.s.sound:
            play_click()
        auto_done = False
        if self.s.wants_auto():
            # Priority #1: clear shoot on ViGEm immediately (burst), then keep suppressing.
            FEEDER.force_release_shoot(self.s.button)
            FEEDER.tick(self.s.button)
            vk = KEYBOARD_SHOOT_KEYS.get(self.s.keyboard_shoot, 0)
            send_key_up(vk)
            send_key_tap(vk)  # edge for games that ignore lone KEYUP
            auto_done = True
            elapsed_ms = (now - t0) * 1000
            st, detail, active, hh = FEEDER.snapshot()
            # Observe virtual slot: shoot bit must be clear after burst (proof for logs).
            virt_btn = -1
            try:
                idx_v = next(iter(FEEDER.virtual_slots)) if FEEDER.virtual_slots else None
                if idx_v is not None and XINPUT is not None:
                    stt = XINPUT_STATE()
                    if XINPUT.XInputGetState(idx_v, ctypes.byref(stt)) == 0:
                        virt_btn = int(stt.Gamepad.wButtons)
            except Exception:
                virt_btn = -1
            mask = BUTTONS.get(self.s.button, 0x4000)
            cleared = (virt_btn >= 0) and ((virt_btn & mask) == 0)
            debug_log(
                f"CUE {source} elapsed={elapsed_ms:.1f}ms button={self.s.button} "
                f"mode={self.s.cue_mode} suppress=1 virt_buttons=0x{(virt_btn if virt_btn >= 0 else 0):04X} "
                f"shoot_cleared={cleared} feeder={st}/{detail!r} "
                f"active={active} hidhide={hh} steam={steam_running()}"
            )
            self.events.put(("cue", now))
            self.events.put(("release", (now - t0, source)))
            # Feedback only: Learn Word / Learn Meter after Auto-Release (never the cue).
            if self.s.wants_grade_learn():
                LEARNER.begin_shot()
                TIMING_OCR.arm(
                    self.events,
                    getattr(self.s, "ocr_roi", None),
                    learn_on=bool(self.s.wants_grade_learn()),
                )
        else:
            # HUD-only cue still records a result when the finger later lifts; flash now.
            self.events.put(("cue", now))
        return True, auto_done

    # Require shoot UP this long before ending a latched hold (filters stepback XInput flicker).
    RELEASE_DEBOUNCE_S = 0.12
    # After stick centers mid step-jump, X often flickers UP longer than standing debounce.
    MOTION_RELEASE_DEBOUNCE_S = 0.35
    # Left-stick magnitude (XInput ±32767) treated as running / step-jump engagement.
    STICK_ENGAGED = 10000

    @staticmethod
    def _stick_engaged(pad):
        if pad is None:
            return False
        lx, ly = int(pad.sThumbLX), int(pad.sThumbLY)
        return (lx * lx + ly * ly) >= (Timer.STICK_ENGAGED * Timer.STICK_ENGAGED)

    def run(self):
        if IS_WIN:
            ctypes.windll.winmm.timeBeginPeriod(1)
        held = fired = shown = auto_done = False
        motion_hold = False
        t0, last_pad, home, end = 0.0, "init", False, False
        up_since = None
        last_feeder_status = None
        cue_source = "timer"
        mask = BUTTONS.get(self.s.button, 0x4000)
        last_pad_struct = None
        try:
            while self.running:
                mask = BUTTONS.get(self.s.button, 0x4000)
                if IS_WIN:
                    h = bool(user32.GetAsyncKeyState(0x24) & 0x8000)  # VK_HOME: panel
                    if h and not home:
                        self.events.put(("toggle", None))
                    home = h
                    e = bool(user32.GetAsyncKeyState(0x23) & 0x8000)  # VK_END: overlay on/off
                    if e and not end:
                        self.events.put(("enable", None))
                    end = e

                pad_struct = None
                # Keep ViGEm mirror warm whenever Auto-Release or Xbox Macro is on.
                if self.s.wants_auto():
                    pad, btn = FEEDER.tick(self.s.button)
                    st, detail, _, _ = FEEDER.snapshot()
                    if (st, detail) != last_feeder_status:
                        self.events.put(("feeder", (st, detail)))
                        last_feeder_status = (st, detail)
                    if pad is None:
                        # Fall back to raw read if feeder has no physical pad yet.
                        pad, pad_struct = read_pad_state(FEEDER.virtual_slots)
                        btn = pad_struct.wButtons if pad_struct else 0
                    else:
                        # Prefer last feeder sample for stick engagement checks.
                        pad_struct = FEEDER.last_physical_pad()
                else:
                    pad, pad_struct = read_pad_state()
                    btn = pad_struct.wButtons if pad_struct else 0
                    FEEDER.clear_suppress()
                    FEEDER.set_latch_shoot(False)

                if pad_struct is not None:
                    last_pad_struct = pad_struct
                if pad != last_pad:
                    self.events.put(("pad", pad))
                    last_pad = pad
                now = time.perf_counter()
                stick_on = self._stick_engaged(pad_struct or last_pad_struct)
                # Raw shoot from physical (or missing pad). While a hold is latched, ignore brief
                # XInput drops / stick-induced flicker so t0 and ViGEm X do not restart mid-shot.
                if pad is None and held:
                    raw_down = True
                else:
                    raw_down = bool(btn & mask)
                if held and stick_on:
                    # Sticky: stick may center before the contested/run green window opens.
                    motion_hold = True
                if raw_down:
                    up_since = None
                    down = True
                elif held and not fired and self.s.wants_auto() and motion_hold:
                    # Run / step-jump: keep latched through stick return + X flicker until cue.
                    if stick_on or raw_down:
                        up_since = None
                        down = True
                    else:
                        if up_since is None:
                            up_since = now
                        down = (now - up_since) < self.MOTION_RELEASE_DEBOUNCE_S
                elif held:
                    if up_since is None:
                        up_since = now
                    down = (now - up_since) < self.RELEASE_DEBOUNCE_S
                else:
                    down = False
                # Timing starts when the button goes down, but nothing shows until it has been
                # held past hold_ms, so quick taps (steals, passes) never trigger the meter.
                if down and not held:
                    held, t0, fired, shown, auto_done = True, now, False, False, False
                    motion_hold = bool(stick_on or self.s.contested_hold)
                    up_since = None
                    cue_source = "timer"
                    FEEDER.clear_suppress()
                    FEEDER.set_latch_shoot(True)
                    # Push one latched report immediately so ViGEm X is asserted before stick moves.
                    if self.s.wants_auto():
                        FEEDER.tick(self.s.button)
                    METER_CUE.reset()
                    if self.s.wants_auto() or self.s.uses_meter_cue():
                        debug_log._force = True
                        st, detail, active, hh = FEEDER.snapshot()
                        bonus_s = self.s.motion_bonus_s(motion_hold)
                        debug_log(
                            f"HOLD start button={self.s.button} target={self.s.target_s:.3f}s "
                            f"cue={self.s.target_s + bonus_s:.3f}s bonus_ms={int(bonus_s * 1000)} "
                            f"mode={self.s.cue_mode} hold_ms={self.s.hold_ms} stick={int(stick_on)} "
                            f"motion={int(motion_hold)} contested={int(self.s.contested_hold)} "
                            f"feeder={st}/{detail!r} active={active} hidhide={hh}"
                        )
                elif held and down:
                    # Meter tap-filter: wait hold_ms before showing HUD (steals/passes).
                    if not shown and self.s.enabled and now - t0 >= self.s.hold_ms / 1000:
                        shown = True
                        self.events.put(("press", t0))
                    # Open-loop timer FIRST (never blocked by meter capture — meter is async).
                    # Motion/contested use a longer cue so standing base ms still works unguarded.
                    bonus_s = self.s.motion_bonus_s(motion_hold)
                    cue_target_s = self.s.target_s + bonus_s
                    timer_due = False
                    if self.s.uses_timer_cue():
                        timer_due = now - t0 >= cue_target_s - self.s.offset_ms / 1000
                    meter_hit = False
                    if not fired and self.s.uses_meter_cue():
                        meter_hit = METER_CUE.poll(now)  # non-blocking read of side-thread sample
                    # Fire when selected source(s) say so. Auto path need not wait for HUD shown.
                    should = False
                    if not fired and (shown or self.s.wants_auto()):
                        if self.s.cue_mode == "timer" and timer_due:
                            should, cue_source = True, "timer"
                        elif self.s.cue_mode == "meter":
                            # Meter preferred; when Auto/Macro is on, always fall back to open-loop
                            # timer so a dead pixel watch can never block release (green=0 forever).
                            if meter_hit:
                                should, cue_source = True, "meter"
                            elif timer_due and self.s.wants_auto():
                                should, cue_source = True, "timer-fallback"
                        elif self.s.cue_mode == "both":
                            # Prefer timer on time — reliable open-loop; meter can only fire early.
                            if timer_due:
                                should, cue_source = True, "timer"
                            elif meter_hit:
                                should, cue_source = True, "meter"
                    if should:
                        if not shown:
                            shown = True
                            self.events.put(("press", t0))
                        if bonus_s > 0:
                            debug_log(
                                f"CUE extend elapsed={(now - t0)*1000:.1f}ms base={self.s.target_s:.3f}s "
                                f"cue={cue_target_s:.3f}s bonus_ms={int(bonus_s * 1000)} "
                                f"motion={int(motion_hold)} stick={int(stick_on)}"
                            )
                        # Cue clears shoot; drop latch so suppress owns the virtual report.
                        FEEDER.set_latch_shoot(False)
                        fired, auto_done = self._fire_cue(t0, now, cue_source)
                    elif auto_done and self.s.wants_auto():
                        # Keep pushing cleared shoot while finger still down.
                        FEEDER.tick(self.s.button)
                elif held and not down:
                    # Last chance: if the open-loop timer is already due, fire instead of abandoning
                    # (seen in logs as HOLD end ~target with fired=False during step-jump).
                    bonus_s = self.s.motion_bonus_s(motion_hold)
                    cue_target_s = self.s.target_s + bonus_s
                    timer_due = (
                        self.s.wants_auto()
                        and not fired
                        and self.s.uses_timer_cue()
                        and (now - t0 >= cue_target_s - self.s.offset_ms / 1000)
                    )
                    if timer_due:
                        if not shown:
                            shown = True
                            self.events.put(("press", t0))
                        FEEDER.set_latch_shoot(False)
                        fired, auto_done = self._fire_cue(t0, now, "timer-late")
                        debug_log(
                            f"HOLD end-rescue cue elapsed={(now - t0)*1000:.1f}ms "
                            f"cue={cue_target_s:.3f}s motion={int(motion_hold)} "
                            f"stick={int(stick_on)} (shoot-up at target during stick/flicker)"
                        )
                        # Stay held with suppress; require a fresh UP debounce before ending.
                        up_since = now
                    else:
                        if self.s.wants_auto() or self.s.uses_meter_cue():
                            debug_log(
                                f"HOLD end elapsed={(now - t0)*1000:.1f}ms fired={fired} "
                                f"auto_done={auto_done} stick={int(stick_on)} "
                                f"motion={int(motion_hold)} meter={METER_CUE.detail}"
                            )
                        held = False
                        motion_hold = False
                        up_since = None
                        METER_CUE.stop_watch()
                        FEEDER.set_latch_shoot(False)
                        FEEDER.clear_suppress()
                        if shown and not auto_done:
                            self.events.put(("release", (now - t0, "manual")))
                        auto_done = False
                time.sleep(0.001)
        finally:
            FEEDER.set_latch_shoot(False)
            FEEDER.set_wanted(False)
            if IS_WIN:
                ctypes.windll.winmm.timeEndPeriod(1)


# --------------------------------------------------------------------------- release editor (shared by panel + Xbox Macro)
RELEASE_STEP_S = 0.001  # − / + step = 1 ms


class BigReleaseEdit(QLineEdit):
    """Large release readout. Click (or Tab) to type seconds; Enter / focus-out commits."""

    def __init__(self, on_commit, parent=None):
        super().__init__(parent)
        self.setObjectName("big")
        self.setAlignment(Qt.AlignCenter)
        self.setFrame(False)
        self.setToolTip("Click to type release time in seconds (e.g. 0.350)")
        self._on_commit = on_commit
        self._guard = False
        self.editingFinished.connect(self._commit)

    def show_seconds(self, value):
        if self._guard or self.hasFocus():
            return
        self.blockSignals(True)
        self.setText(f"{float(value):.3f}")
        self.blockSignals(False)

    def focusInEvent(self, e):
        super().focusInEvent(e)
        self.selectAll()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.clearFocus()
            return
        if e.key() == Qt.Key_Escape:
            self._guard = True
            try:
                self.clearFocus()
            finally:
                self._guard = False
            self._on_commit(None)  # revert display
            return
        super().keyPressEvent(e)

    def _commit(self):
        if self._guard:
            return
        text = self.text().strip().replace(",", ".")
        try:
            val = float(text)
        except ValueError:
            self._on_commit(None)
            return
        # Allow typing milliseconds (e.g. 350 → 0.350) when clearly not seconds.
        if val > 2.0 and val <= 2000:
            val = val / 1000.0
        val = round(min(2.0, max(0.05, val)), 3)
        self._on_commit(val)


def apply_release_seconds(owner, seconds):
    """Set base release (seconds), mark archetype Custom, save, refresh linked UIs.

    owner: Panel or XboxMacroBar with .s / .cfg and refresh helpers.
    seconds: None means refresh display only (invalid / cancelled edit).
    """
    if seconds is not None:
        owner.s.release = float(seconds)
        owner.s.archetype = "custom"
        owner.cfg["release"] = owner.s.release
        owner.cfg["archetype"] = "custom"
        owner.s.sync_target()
        save_config(owner.cfg)
    # Refresh this widget + the other surface if present.
    if hasattr(owner, "show_value"):
        owner.show_value()
        if getattr(owner, "arch", None) is not None and seconds is not None:
            i = owner.arch.findData("custom")
            if i >= 0:
                owner.arch.setCurrentIndex(i)
    if hasattr(owner, "sync"):
        owner.sync()
    panel = getattr(owner, "panel", None)
    if panel is not None:
        panel.show_value()
        if seconds is not None:
            i = panel.arch.findData("custom")
            if i >= 0:
                panel.arch.setCurrentIndex(i)
    macro = getattr(owner, "macro", None)
    if macro is not None:
        macro.sync()


# --------------------------------------------------------------------------- theme
THEMES_DIR = os.path.join(APP_DIR, "themes")

DEFAULT_THEME = {
    "accent": "#2BE47A",          # buttons, perfect release, cue glow
    "panel_bg": "#0E1016",        # panel background
    "panel_opacity": 91,          # %
    "text": "#E9EDF3",
    "muted": "#8B94A5",           # labels and captions
    "meter_fill": "#FFFFFF",      # meter fill before the cue
    "meter_zone": "#2BE47A",      # green window around your release time
    "meter_bg": "#0A0C12",        # box behind the meter
    "meter_bg_opacity": 67,       # %
    "radius": 18,                 # panel corner radius, px
    "meter_width": 340,
    "meter_height": 16,
    "meter_y": 62,                # % from the top of the game window
    "font": FONT,
    "font_size": 13,
}

THEME_COLORS = [("accent", "Accent"), ("panel_bg", "Panel"), ("text", "Text"), ("muted", "Labels"),
                ("meter_fill", "Meter fill"), ("meter_zone", "Green zone"), ("meter_bg", "Meter box")]
THEME_SLIDERS = [("panel_opacity", "Panel opacity", 30, 100, "%"), ("radius", "Corner radius", 0, 30, "px"),
                 ("font_size", "Font size", 10, 18, "px"), ("meter_width", "Meter width", 160, 720, "px"),
                 ("meter_height", "Meter height", 6, 40, "px"), ("meter_y", "Meter position", 5, 95, "%"),
                 ("meter_bg_opacity", "Meter box opacity", 0, 100, "%")]


def clean_theme(t):
    out = dict(DEFAULT_THEME)
    if isinstance(t, dict):
        for k, v in t.items():
            if k in DEFAULT_THEME and type(v) is type(DEFAULT_THEME[k]):
                out[k] = v
    for k, _ in THEME_COLORS:
        if not QColor(out[k]).isValid():
            out[k] = DEFAULT_THEME[k]
    for k, _, lo, hi, _ in THEME_SLIDERS:
        out[k] = max(lo, min(hi, int(out[k])))
    return out


def list_themes():
    try:
        return sorted(f[:-5] for f in os.listdir(THEMES_DIR) if f.lower().endswith(".json"))
    except OSError:
        return []


def qc(hex_color, alpha=255):
    c = QColor(hex_color)
    c.setAlpha(alpha)
    return c


def rgba(hex_color, alpha):
    c = QColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha})"


def on_color(hex_color):
    """Dark or light text, whichever reads better on this color."""
    return "#06140C" if QColor(hex_color).lightnessF() > 0.55 else "#FFFFFF"


# --------------------------------------------------------------------------- HUD layer
def _learn_nudge_label(grade, applied=False):
    """Overlay Learn delta from grade: +5 / −5 / 0 ms (never fake PERFECT)."""
    if grade in ("early", "slightly_early"):
        return "+5 ms"
    if grade in ("late", "slightly_late"):
        return "−5 ms"
    if grade == "excellent":
        return "0 ms"
    return "—"


class Hud(QWidget):
    """Game-sized, click-through, transparent layer over the game. Draws the release meter."""

    def __init__(self, s, theme):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.s, self.t = s, theme
        self.t0 = None          # press time
        self.released = None    # seconds held
        self.cue_at = None
        self.fade_until = 0.0
        self.toast = None
        self.demo = False       # theme editor open: draw a still sample meter
        # Post-release OCR cue (game flash) — never a dial "PERFECT" / "ON TIME".
        self.ocr_label = ""
        self.ocr_nudge = ""
        self.tick = QTimer(self, interval=8, timeout=self.update)

    def place(self, rect):
        x, y, w, h = rect
        if self.geometry().getRect() != (x, y, w, h):
            self.setGeometry(x, y, w, h)

    def set_demo(self, on):
        self.demo = on
        if on:
            self.ocr_label = "Excellent"
            self.ocr_nudge = "0 ms"
        self.update()

    def show_toast(self, text, color):
        self.toast = (text, color, time.perf_counter() + 1.2)
        self.tick.start()
        self.update()

    def on_press(self, t):
        self.t0, self.released, self.cue_at = t, None, None
        self.ocr_label, self.ocr_nudge = "", ""
        self.tick.start()

    def on_cue(self, t):
        self.cue_at = t

    def on_release(self, dur):
        self.released = dur
        self.ocr_label, self.ocr_nudge = "", ""
        # Hold long enough for OCR flash (~1s) before fade.
        self.fade_until = time.perf_counter() + 2.8

    def set_ocr_cue(self, label, nudge, color_key="accent"):
        """Show 2K flash grade + Learn delta on the meter (Early / Late / Excellent)."""
        self.ocr_label = label or ""
        self.ocr_nudge = nudge or "—"
        self._ocr_cue_color = color_key
        self.fade_until = time.perf_counter() + 2.4
        self.tick.start()
        self.update()

    def paintEvent(self, _):
        now = time.perf_counter()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = self.t
        if self.toast:
            text, color, until = self.toast
            if now > until:
                self.toast = None
            else:
                p.setOpacity(max(0.0, min(1.0, (until - now) / 0.4)))
                r = QRectF(self.width() / 2 - 110, self.height() * 0.08, 220, 40)
                p.setPen(Qt.NoPen)
                p.setBrush(qc(t["meter_bg"], 200))
                p.drawRoundedRect(r, 20, 20)
                p.setFont(QFont(t["font"], 12, QFont.DemiBold))
                p.setPen(QColor(color))
                p.drawText(r, Qt.AlignCenter, text)
                p.setOpacity(1.0)
        if self.t0 is not None and self.released is not None and now > self.fade_until:
            self.t0 = None
        if self.t0 is None and not self.demo:
            if not self.toast:
                self.tick.stop()
            p.end()
            return

        if self.t0 is None:   # demo: a finished shot, 12 ms late
            released, cue_at = self.s.target_s + 0.012, now - 1
        else:
            released, cue_at = self.released, self.cue_at
            if released is not None:
                p.setOpacity(max(0.0, min(1.0, (self.fade_until - now) / 0.5)))

        W, H = t["meter_width"], t["meter_height"]
        span = max(self.s.target_s * 1.35, 0.25)
        elapsed = released if released is not None else now - self.t0
        frac = min(elapsed / span, 1.0)
        tgt = self.s.target_s / span
        win = 0.015 / span
        bar = QRectF(self.width() / 2 - W / 2, self.height() * t["meter_y"] / 100, W, H)
        rad = H / 2

        # box behind the meter
        p.setPen(Qt.NoPen)
        p.setBrush(qc(t["meter_bg"], int(255 * t["meter_bg_opacity"] / 100)))
        p.drawRoundedRect(bar.adjusted(-14, -12, 14, 18 + t["font_size"] * 1.4), 14, 14)

        # track and green zone
        p.setBrush(QColor(255, 255, 255, 28))
        p.drawRoundedRect(bar, rad, rad)
        p.setBrush(qc(t["meter_zone"], 90))
        p.drawRect(QRectF(bar.left() + (tgt - win) * W, bar.top(), 2 * win * W, H))

        # fill
        hot = cue_at is not None and self.s.flash
        fill = QRectF(bar.left(), bar.top(), max(H, frac * W), H)
        g = QLinearGradient(fill.topLeft(), fill.topRight())
        if hot:
            g.setColorAt(0, qc(t["accent"]).darker(130))
            g.setColorAt(1, qc(t["accent"]))
        else:
            g.setColorAt(0, qc(t["meter_fill"], 90))
            g.setColorAt(1, qc(t["meter_fill"], 210))
        clip = QPainterPath()
        clip.addRoundedRect(bar, rad, rad)
        p.setClipPath(clip)
        p.setBrush(g)
        p.drawRect(fill)
        p.setClipping(False)

        # glow pulse at the cue
        if hot and released is None:
            a = max(0.0, 1 - (now - cue_at) / 0.25)
            if a > 0:
                p.setPen(QPen(qc(t["accent"], int(200 * a)), 3))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(bar.adjusted(-4, -4, 4, 4), rad + 4, rad + 4)

        # target tick
        tx = bar.left() + tgt * W
        p.setPen(QPen(qc(t["text"]), 2))
        p.drawLine(int(tx), int(bar.top() - 5), int(tx), int(bar.bottom() + 5))

        # result: hold time + OCR flash grade + Learn delta (never dial PERFECT / ON TIME).
        if released is not None:
            rx = bar.left() + frac * W
            grade = self.ocr_label if not self.demo or self.ocr_label else ""
            nudge = self.ocr_nudge
            if grade:
                gkey = grade.lower()
                if "excellent" in gkey:
                    col = qc(t["accent"])
                elif "early" in gkey:
                    col = qc(WARN)
                else:
                    col = qc(BAD)
                txt = f"{released:.3f}s   {grade}  {nudge or '—'}"
            else:
                col = qc(t["muted"])
                txt = f"{released:.3f}s"
            p.setPen(QPen(col, 3))
            p.drawLine(int(rx), int(bar.top() - 7), int(rx), int(bar.bottom() + 7))
            f = QFont(t["font"])
            f.setPixelSize(t["font_size"] + 2)
            f.setWeight(QFont.DemiBold)
            p.setFont(f)
            p.setPen(col)
            p.drawText(QRectF(bar.left() - 20, bar.bottom() + 6, W + 40, t["font_size"] * 1.8), Qt.AlignCenter, txt)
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


def build_qss(t):
    f, acc, txt, mut = t["font_size"], t["accent"], t["text"], t["muted"]
    r = t["radius"]
    br = max(2, min(12, r * 10 // 18))     # control radius follows the panel radius
    return f"""
* {{ font-family: "{t['font']}", "Segoe UI", sans-serif; color: {txt}; font-size: {f}px; }}
#card {{ background: {rgba(t['panel_bg'], int(255 * t['panel_opacity'] / 100))};
        border: 1px solid rgba(255,255,255,22); border-radius: {r}px; }}
QLabel#title {{ font-size: {f - 1}px; font-weight: 700; letter-spacing: 3px; color: {mut}; }}
QLabel#big, QLineEdit#big {{ font-size: {round(f * 3.4)}px; font-weight: 600; }}
QLineEdit#big {{ background: transparent; border: 1px solid transparent; padding: 0 6px;
                 min-height: 48px; min-width: 118px; selection-background-color: {rgba(acc, 90)}; }}
QLineEdit#big:focus {{ border: 1px solid {rgba(acc, 200)}; background: rgba(255,255,255,10); }}
QLabel#unit {{ font-size: {f + 3}px; color: {mut}; padding-bottom: 8px; }}
QLabel#cap {{ font-size: {f - 2}px; font-weight: 600; letter-spacing: 1.5px; color: {mut}; }}
QLabel#status {{ font-size: {f - 1}px; color: {mut}; }}
QLabel#hint {{ font-size: {f - 2}px; color: {rgba(mut, 150)}; }}
QLabel#val {{ font-size: {f - 1}px; color: {mut}; min-width: 52px; }}
QLabel#status, QLabel#hint, QLabel#cap {{ min-width: 0; }}
QPushButton {{ background: rgba(255,255,255,14); border: 1px solid rgba(255,255,255,18);
              border-radius: {br}px; padding: 7px 12px; }}
QPushButton:hover {{ background: rgba(255,255,255,30); }}
QPushButton:pressed {{ background: rgba(255,255,255,8); }}
QPushButton#round {{ border-radius: 20px; min-width: 40px; max-width: 40px; min-height: 40px; max-height: 40px;
                    padding: 0; font-size: {f + 7}px; font-weight: 600; }}
QPushButton#seg {{ border-radius: {max(2, br - 2)}px; padding: 6px 0; min-width: 38px; font-weight: 600; }}
QPushButton#tab {{ border: none; background: transparent; color: {mut}; font-weight: 700;
                  letter-spacing: 2px; padding: 6px 4px; border-radius: 0; border-bottom: 2px solid transparent; }}
QPushButton#tab:checked {{ color: {txt}; border-bottom: 2px solid {acc}; }}
QPushButton#seg:checked, QPushButton#pill:checked {{ background: {acc}; color: {on_color(acc)}; border-color: {acc}; }}
QPushButton#pill {{ padding: 6px 10px; min-width: 52px; }}
QPushButton#close {{ background: transparent; border: none; color: {mut}; font-size: {f + 3}px; padding: 2px 6px; }}
QPushButton#close:hover {{ color: {txt}; }}
QPushButton#swatch {{ min-width: 34px; max-width: 34px; min-height: 22px; max-height: 22px; padding: 0;
                     border: 2px solid rgba(255,255,255,40); border-radius: 6px; }}
QComboBox, QSpinBox, QLineEdit, QFontComboBox {{ background: rgba(255,255,255,12); border: 1px solid rgba(255,255,255,20);
              border-radius: {br}px; padding: 4px 10px; min-height: 26px; min-width: 0; }}
QComboBox {{ max-width: 16777215; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {t['panel_bg']}; border: 1px solid rgba(255,255,255,30);
              selection-background-color: {rgba(acc, 70)}; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 0; }}
QSlider::groove:horizontal {{ height: 4px; background: rgba(255,255,255,30); border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {acc}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {txt}; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }}
QToolTip {{ background: {t['panel_bg']}; color: {txt}; border: 1px solid rgba(255,255,255,40); }}
"""


def dot(color):
    return f'<span style="color:{color}">●</span>'


class Panel(QWidget):
    def __init__(self, cfg, s, hud, theme, parent=None, embedded=False):
        self.embedded = bool(embedded)
        if self.embedded:
            super().__init__(parent)
        else:
            super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
            self.setAttribute(Qt.WA_TranslucentBackground)
        self.cfg, self.s, self.hud, self.t = cfg, s, hud, theme
        self.game = None
        self.dragged = False
        self._drag = None

        self.card = QFrame(self, objectName="card")
        outer = QVBoxLayout(self)
        if self.embedded:
            # Sheet inside Macro — no second top-level chrome / shadow.
            # Width tracks Macro via apply_content_width (not a fixed narrow column).
            outer.setContentsMargins(0, 8, 0, 0)
            self.card.setMinimumWidth(280)
            self.card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        else:
            self.card.setGraphicsEffect(QGraphicsDropShadowEffect(
                self.card, blurRadius=40, offset=QPoint(0, 10), color=QColor(0, 0, 0, 160)))
            outer.setContentsMargins(20, 14, 20, 26)
            self.card.setFixedWidth(440)
        outer.addWidget(self.card)
        outer.setSizeConstraint(QLayout.SetFixedSize)   # panel always hugs the visible tab
        v = QVBoxLayout(self.card)
        # Embedded: tighter side padding so content uses Macro width (parent already pads).
        side = 4 if self.embedded else 20
        v.setContentsMargins(side, 14 if self.embedded else 16, side, 14 if self.embedded else 16)
        v.setSpacing(10)

        # header
        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("SETTINGS" if self.embedded else "SHOT TIMER", objectName="title"))
        hdr.addStretch()
        if self.embedded:
            done = QPushButton("Done", objectName="pill", clicked=self._collapse_embedded)
            done.setToolTip("Hide Full settings (stay in Macro)")
            hdr.addWidget(done)
        else:
            x = QPushButton("✕", objectName="close", clicked=QApplication.quit)
            x.setToolTip("Quit")
            hdr.addWidget(x)
        v.addLayout(hdr)
        # Feeder / pad status on its own wrapping row (never crushed beside Done).
        self.pad_lbl = QLabel(objectName="status")
        self.pad_lbl.setWordWrap(True)
        self.pad_lbl.setMinimumWidth(0)
        v.addWidget(self.pad_lbl)

        # tabs
        tabs = QHBoxLayout()
        tabs.setSpacing(18)
        self.tab_group = QButtonGroup(self)
        for i, name in enumerate(("TIMER", "THEME")):
            b = QPushButton(name, objectName="tab", checkable=True)
            b.setChecked(i == 0)
            self.tab_group.addButton(b, i)
            tabs.addWidget(b)
        tabs.addStretch()
        v.addLayout(tabs)
        self.pages = [self._timer_page(), self._theme_page()]   # only the active tab is shown
        for pg in self.pages:
            v.addWidget(pg)
        self.tab = 0
        self.tab_group.idClicked.connect(self.set_tab)
        hint = ("END  overlay on / off   ·   drag Macro to move" if self.embedded
                else "HOME  panel / macro   ·   END  overlay on / off   ·   drag to move")
        v.addWidget(QLabel(hint, objectName="hint", alignment=Qt.AlignCenter))

        self.sync_enabled()
        self.refresh_windows()
        self.show_value()
        self.set_pad(None)
        self.apply_theme()
        self.set_tab(0)

    def _collapse_embedded(self):
        macro = getattr(self, "macro", None)
        if macro is not None and hasattr(macro, "set_full_open"):
            macro.set_full_open(False)

    # ---------------------------------------------------------------- timer tab
    def _timer_page(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(10)
        s = self.s

        big = QHBoxLayout()
        big.addWidget(QPushButton("−", objectName="round", clicked=lambda: self.nudge(-RELEASE_STEP_S)))
        big.addStretch()
        self.big = BigReleaseEdit(self._commit_release, self)
        big.addWidget(self.big)
        big.addWidget(QLabel("s", objectName="unit"), 0, Qt.AlignBottom)
        big.addStretch()
        big.addWidget(QPushButton("+", objectName="round", clicked=lambda: self.nudge(RELEASE_STEP_S)))
        v.addLayout(big)
        self.last = QLabel("Take a shot to see your release", objectName="status", alignment=Qt.AlignCenter)
        self.last.setWordWrap(True)
        self.last.setMinimumWidth(0)
        v.addWidget(self.last)
        v.addWidget(self._sep())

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

        v.addWidget(QLabel("ARCHETYPE", objectName="cap"))
        self.arch = QComboBox()
        for key, label in ARCHETYPE_LABELS:
            self.arch.addItem(label, key)
        i = self.arch.findData(s.archetype)
        self.arch.setCurrentIndex(max(i, 0))
        self.arch.activated.connect(self.pick_archetype)
        self.arch.setToolTip("Presets set the base release time. Custom keeps your manual value.")
        v.addWidget(self.arch)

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
        self.hold.setToolTip(
            "Presses shorter than this (steals, passes) never show the meter. "
            "Xbox Macro / Auto-Release still fire at your release time even if it is shorter."
        )
        col.addWidget(self.hold)
        row.addLayout(col)
        v.addLayout(row)

        row = QHBoxLayout()
        col = QVBoxLayout()
        col.addWidget(QLabel("ANIM SPEED", objectName="cap"))
        # 50–200% stored as 0.50–2.00
        self.speed = QSpinBox(minimum=50, maximum=200, singleStep=5, suffix=" %",
                              value=int(round(s.animation_speed * 100)))
        self.speed.valueChanged.connect(self.set_animation_speed)
        self.speed.setToolTip("Multiplies your release time (100% = as set). Match equipped jumper speed.")
        col.addWidget(self.speed)
        row.addLayout(col)
        row.addSpacing(6)
        col = QVBoxLayout()
        col.addWidget(QLabel("KB SHOOT", objectName="cap"))
        self.kb = QComboBox()
        for name in KEYBOARD_SHOOT_KEYS:
            self.kb.addItem(name)
        ki = self.kb.findText(s.keyboard_shoot)
        self.kb.setCurrentIndex(max(ki, 0))
        self.kb.activated.connect(lambda _: self.set_attr("keyboard_shoot", self.kb.currentText()))
        self.kb.setToolTip("Keyboard key Auto-Release sends KEYUP for. Bind the same key to shoot in-game.")
        col.addWidget(self.kb)
        row.addLayout(col)
        v.addLayout(row)

        v.addWidget(QLabel("CUE", objectName="cap"))
        # Two rows so "Auto-Release" / "Overlay ON" never clip on the fixed-width card.
        tg = QHBoxLayout()
        tg.setSpacing(6)
        for key, label in (("sound", "Sound"), ("flash", "Flash")):
            b = QPushButton(label, objectName="pill", checkable=True)
            b.setChecked(getattr(s, key))
            b.toggled.connect(lambda on, k=key: self.set_attr(k, on))
            tg.addWidget(b)
        tg.addWidget(QPushButton("Test", objectName="pill", clicked=self.test_cue))
        tg.addStretch()
        v.addLayout(tg)
        tg2 = QHBoxLayout()
        tg2.setSpacing(6)
        self.auto_btn = QPushButton("Auto-Release", objectName="pill", checkable=True)
        self.auto_btn.setChecked(s.auto_release)
        self.auto_btn.setToolTip(
            "OFFLINE / PRACTICE ONLY. At the cue: clear shoot on the ViGEm virtual pad "
            "(Xbox / Remote Play) and send KB SHOOT key-up as fallback. Needs ViGEmBus; "
            "HidHide recommended so the game sees only the virtual pad."
        )
        self.auto_btn.toggled.connect(lambda on: self.set_attr("auto_release", on))
        tg2.addWidget(self.auto_btn, 1)
        self.on_btn = QPushButton(objectName="pill", checkable=True,
                                  clicked=lambda: self.set_enabled(self.on_btn.isChecked()))
        self.on_btn.setToolTip("END turns the overlay on / off without opening this panel")
        tg2.addWidget(self.on_btn, 1)
        v.addLayout(tg2)

        v.addWidget(QLabel("CUE SOURCE", objectName="cap"))
        src = QHBoxLayout()
        src.setSpacing(6)
        self.cue_group = QButtonGroup(self)
        for key, label in CUE_MODE_LABELS:
            b = QPushButton(label, objectName="pill", checkable=True)
            b.setChecked(s.cue_mode == key)
            self.cue_group.addButton(b)
            b.setProperty("cue_mode", key)
            tip = {
                "timer": "Open-loop: fire at your release time (default).",
                "meter": "Prefer on-screen meter green (pixels). With Auto/Macro ON, falls back to the timer so release never stalls.",
                "both": "Fire on meter green or timer — whichever first (backup path).",
            }[key]
            b.setToolTip(tip)
            src.addWidget(b, 1)
        self.cue_group.buttonClicked.connect(self.pick_cue_mode)
        v.addLayout(src)
        learn_row = QHBoxLayout()
        learn_row.setSpacing(6)
        self.learn_btn = QPushButton("Adaptive Learn", objectName="pill", checkable=True)
        self.learn_btn.setChecked(bool(s.adaptive_learn))
        self.learn_btn.setToolTip(
            "OFF by default. When ON, nudges release only from manual early/late feedback "
            "(never from Auto timer/meter cues, never below 0.20s). Does not read game memory."
        )
        self.learn_btn.toggled.connect(lambda on: self.set_attr("adaptive_learn", bool(on)))
        learn_row.addWidget(self.learn_btn, 1)
        v.addLayout(learn_row)
        grade_row = QHBoxLayout()
        grade_row.setSpacing(6)
        self.ocr_learn_btn = QPushButton("Learn", objectName="pill", checkable=True)
        self.ocr_learn_btn.setChecked(bool(s.ocr_learn))
        self.ocr_learn_btn.setToolTip(
            "ONE Learn: fuse meter tip + OCR text. Early +5 / Excellent 0 / Late −5. "
            "Prefer tip; Word confirms; hue never invents; green never nudges. No DLL."
        )
        self.ocr_learn_btn.toggled.connect(lambda on: self.set_attr("ocr_learn", bool(on)))
        grade_row.addWidget(self.ocr_learn_btn, 1)
        v.addLayout(grade_row)
        # Legacy aliases for Macro sync helpers.
        self.learn_word_btn = self.ocr_learn_btn
        self.learn_meter_btn = self.ocr_learn_btn
        self.ocr_btn = self.ocr_learn_btn
        # Status lines get full width so they wrap/reflow with Macro widen — not squeezed beside pills.
        self.learn_lbl = QLabel(objectName="status")
        self.learn_lbl.setWordWrap(True)
        self.learn_lbl.setMinimumWidth(0)
        v.addWidget(self.learn_lbl)
        self.ocr_lbl = QLabel(objectName="status")
        self.ocr_lbl.setWordWrap(True)
        self.ocr_lbl.setMinimumWidth(0)
        self.ocr_lbl.setText(f"{dot(self.t['muted'])} OCR grade: —")
        v.addWidget(self.ocr_lbl)

        contested_cap = QLabel("CONTESTED / ON-MOVE", objectName="cap")
        contested_cap.setWordWrap(True)
        contested_cap.setMinimumWidth(0)
        v.addWidget(contested_cap)
        self.contested_btn = QPushButton("Contested +", objectName="pill", checkable=True)
        self.contested_btn.setChecked(bool(s.contested_hold))
        self.contested_btn.setToolTip(
            "When ON, Auto-Release holds longer by Motion extra ms for guarded standing jumpers. "
            "Run / step-jump stick motion adds the same extra automatically."
        )
        self.contested_btn.toggled.connect(lambda on: self.set_attr("contested_hold", bool(on)))
        v.addWidget(self.contested_btn)
        motion_row = QHBoxLayout()
        motion_row.setSpacing(6)
        extra_lab = QLabel("extra", objectName="cap")
        extra_lab.setWordWrap(True)
        motion_row.addWidget(extra_lab)
        self.motion_extra = QSpinBox(
            minimum=0, maximum=400, singleStep=10, suffix=" ms", value=int(s.motion_extra_ms)
        )
        self.motion_extra.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.motion_extra.setMinimumWidth(0)
        self.motion_extra.setToolTip(
            "Added to the open-loop cue when left stick is engaged during the hold, "
            "or when Contested + is ON. Standing unguarded uses base release only."
        )
        self.motion_extra.valueChanged.connect(lambda val: self.set_attr("motion_extra_ms", int(val)))
        motion_row.addWidget(self.motion_extra, 1)
        v.addLayout(motion_row)
        v.addWidget(self._sep())

        game_cap = QLabel("GAME WINDOW", objectName="cap")
        game_cap.setWordWrap(True)
        v.addWidget(game_cap)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.win = QComboBox()
        self.win.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.win.setMinimumWidth(0)
        self.win.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.win.setMinimumContentsLength(8)
        self.win.activated.connect(self.pick_window)
        row.addWidget(self.win, 1)
        ref = QPushButton("↻", clicked=self.refresh_windows)
        ref.setToolTip("Refresh window list")
        row.addWidget(ref, 0)
        v.addLayout(row)
        self.game_lbl = QLabel(objectName="status")
        self.game_lbl.setWordWrap(True)
        self.game_lbl.setMinimumWidth(0)
        v.addWidget(self.game_lbl)
        self.admin_btn = QPushButton("Restart as admin", objectName="pill", clicked=restart_as_admin)
        self.admin_btn.hide()
        v.addWidget(self.admin_btn)
        return page

    # ---------------------------------------------------------------- theme tab
    def _theme_page(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 4, 0, 0)
        v.setSpacing(10)

        # saved themes
        v.addWidget(QLabel("SAVED THEMES", objectName="cap"))
        row = QHBoxLayout()
        self.theme_box = QComboBox(editable=True)
        self.theme_box.lineEdit().setPlaceholderText("Theme name")
        self.theme_box.activated.connect(lambda _: self.load_theme())
        row.addWidget(self.theme_box, 1)
        row.addWidget(QPushButton("Load", clicked=self.load_theme))
        row.addWidget(QPushButton("Save", clicked=self.save_theme))
        v.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(QPushButton("Reset to default", clicked=self.reset_theme))
        folder = QPushButton("Open themes folder", clicked=self.open_theme_folder)
        folder.setToolTip(THEMES_DIR)
        row.addWidget(folder)
        v.addLayout(row)
        self.theme_msg = QLabel(objectName="status")
        v.addWidget(self.theme_msg)
        v.addWidget(self._sep())

        # colors: two per row
        v.addWidget(QLabel("COLORS", objectName="cap"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.swatches = {}
        for i, (key, label) in enumerate(THEME_COLORS):
            sw = QPushButton(objectName="swatch", clicked=lambda _=False, k=key: self.pick_color(k))
            sw.setCursor(Qt.PointingHandCursor)
            self.swatches[key] = sw
            r, c = divmod(i, 2)
            grid.addWidget(sw, r, c * 2)
            grid.addWidget(QLabel(label), r, c * 2 + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        v.addLayout(grid)
        v.addWidget(self._sep())

        # sizes
        v.addWidget(QLabel("LOOK & LAYOUT", objectName="cap"))
        grid = QGridLayout()
        grid.setVerticalSpacing(6)
        self.sliders = {}
        for i, (key, label, lo, hi, unit) in enumerate(THEME_SLIDERS):
            sl = QSlider(Qt.Horizontal, minimum=lo, maximum=hi)
            val = QLabel(objectName="val", alignment=Qt.AlignRight | Qt.AlignVCenter)
            sl.valueChanged.connect(lambda x, k=key, u=unit, lab=val: self.set_theme_value(k, x, lab, u))
            self.sliders[key] = (sl, val, unit)
            grid.addWidget(QLabel(label), i, 0)
            grid.addWidget(sl, i, 1)
            grid.addWidget(val, i, 2)
        grid.setColumnStretch(1, 1)
        v.addLayout(grid)
        row = QHBoxLayout()
        row.addWidget(QLabel("Font"))
        self.font_box = QFontComboBox()
        self.font_box.currentFontChanged.connect(lambda f: self.set_theme_value("font", f.family()))
        row.addWidget(self.font_box, 1)
        v.addLayout(row)
        v.addWidget(QLabel("Changes show live on the panel and the meter over the game.",
                           objectName="hint", alignment=Qt.AlignCenter))
        self.refresh_theme_list()
        return page

    def set_tab(self, i):
        self.tab = i
        self.tab_group.button(i).setChecked(True)
        for j, pg in enumerate(self.pages):
            pg.setVisible(j == i)
        self.hud.set_demo(i == 1 and self.isVisible())
        # Height hugs the active tab; width already set by Macro.
        if self.embedded:
            self.adjustSize()

    def apply_content_width(self, card_width):
        """Expand SETTINGS with Macro width so labels/combo reflow instead of clipping."""
        if not self.embedded:
            return
        w = max(280, int(card_width))
        self.card.setFixedWidth(w)
        # Inner text width ≈ card minus side margins (embedded uses 4px each side).
        text_w = max(240, w - 12)
        for lab in (self.pad_lbl, self.last, self.learn_lbl, self.ocr_lbl, self.game_lbl):
            if lab is None:
                continue
            lab.setWordWrap(True)
            lab.setMinimumWidth(0)
            lab.setMaximumWidth(text_w)
        if getattr(self, "win", None) is not None:
            self.win.setMinimumWidth(0)
            self.win.setMaximumWidth(max(160, text_w - 40))
            self.win.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.adjustSize()

    def sync_theme_controls(self):
        for key, sw in self.swatches.items():
            sw.setStyleSheet(f"background: {self.t[key]};")
        for key, (sl, lab, unit) in self.sliders.items():
            sl.blockSignals(True)
            sl.setValue(self.t[key])
            sl.blockSignals(False)
            lab.setText(f"{self.t[key]} {unit}")
        self.font_box.blockSignals(True)
        self.font_box.setCurrentFont(QFont(self.t["font"]))
        self.font_box.blockSignals(False)

    def apply_theme(self, save=True):
        self.setStyleSheet(build_qss(self.t))
        self.sync_theme_controls()
        self.hud.update()
        self.adjustSize()
        if save:
            self.cfg["theme"] = dict(self.t)
            save_config(self.cfg)

    def set_theme_value(self, key, val, label=None, unit=""):
        self.t[key] = val
        if label is not None:
            label.setText(f"{val} {unit}")
        self.apply_theme()

    def pick_color(self, key):
        old = self.t[key]
        dlg = QColorDialog(QColor(old))
        dlg.setWindowTitle("Pick a color")
        dlg.setWindowFlag(Qt.WindowStaysOnTopHint)
        dlg.setOption(QColorDialog.DontUseNativeDialog)
        dlg.currentColorChanged.connect(lambda c: self.set_theme_value(key, c.name().upper()))
        if dlg.exec() != QDialog.Accepted:
            self.set_theme_value(key, old)

    def refresh_theme_list(self, select=""):
        self.theme_box.clear()
        self.theme_box.addItems(list_themes())
        self.theme_box.setCurrentText(select)

    def save_theme(self):
        name = "".join(ch for ch in self.theme_box.currentText().strip() if ch not in '\\/:*?"<>|')
        if not name:
            self.theme_msg.setText(f"{dot(WARN)} Type a name for the theme first.")
            return
        try:
            os.makedirs(THEMES_DIR, exist_ok=True)
            with open(os.path.join(THEMES_DIR, name + ".json"), "w", encoding="utf-8") as f:
                json.dump(self.t, f, indent=2)
        except OSError as e:
            self.theme_msg.setText(f"{dot(BAD)} Couldn't save: {e.strerror}")
            return
        self.refresh_theme_list(name)
        self.theme_msg.setText(f"{dot(self.t['accent'])} Saved themes/{name}.json")

    def load_theme(self):
        name = self.theme_box.currentText().strip()
        try:
            with open(os.path.join(THEMES_DIR, name + ".json"), "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            self.theme_msg.setText(f"{dot(WARN)} No theme called '{name}'.")
            return
        self.t.clear()
        self.t.update(clean_theme(data))
        self.apply_theme()
        self.theme_msg.setText(f"{dot(self.t['accent'])} Loaded {name}")

    def reset_theme(self):
        self.t.clear()
        self.t.update(DEFAULT_THEME)
        self.apply_theme()
        self.theme_msg.setText(f"{dot(self.t['accent'])} Back to the default look")

    def open_theme_folder(self):
        os.makedirs(THEMES_DIR, exist_ok=True)
        if IS_WIN:
            os.startfile(THEMES_DIR)

    @staticmethod
    def _sep():
        f = QFrame()
        f.setFixedHeight(1)
        f.setStyleSheet("background: rgba(255,255,255,18);")
        return f

    # ---------------------------------------------------------------- settings
    def show_value(self):
        # Big number is the live cue target (release × animation speed).
        self.big.show_seconds(self.s.target_s)

    def _commit_release(self, seconds):
        apply_release_seconds(self, seconds)

    def set_attr(self, key, val):
        if key == "motion_extra_ms":
            try:
                val = int(min(400, max(0, int(val))))
            except (TypeError, ValueError):
                val = getattr(self.s, "motion_extra_ms", 140)
        setattr(self.s, key, val)
        self.cfg[key] = val
        if key in ("ocr_learn", "learn_word", "learn_meter"):
            on = bool(val) if key == "ocr_learn" else bool(
                self.s.ocr_learn or self.s.learn_word or self.s.learn_meter or val
            )
            if key == "ocr_learn":
                on = bool(val)
            self.s.ocr_learn = on
            self.s.learn_word = on
            self.s.learn_meter = on
            self.cfg["ocr_learn"] = on
            self.cfg["learn_word"] = on
            self.cfg["learn_meter"] = on
            if on:
                # Grade Learn owns the dial — turn Adaptive off.
                self.s.adaptive_learn = False
                self.cfg["adaptive_learn"] = False
                if getattr(self, "learn_btn", None) is not None:
                    self.learn_btn.blockSignals(True)
                    self.learn_btn.setChecked(False)
                    self.learn_btn.blockSignals(False)
        if key in ("release", "animation_speed"):
            self.s.sync_target()
            self.show_value()
        if key in ("auto_release", "xbox_macro"):
            self.s.sync_feeder()
        save_config(self.cfg)
        macro = getattr(self, "macro", None)
        if macro is not None and key in (
            "release", "animation_speed", "auto_release", "xbox_macro",
            "contested_hold", "motion_extra_ms", "cue_mode", "adaptive_learn",
            "learn_word", "learn_meter", "ocr_learn",
        ):
            macro.sync()

    def pick_cue_mode(self, button):
        mode = button.property("cue_mode") or "timer"
        if mode not in CUE_MODES:
            mode = "timer"
        self.set_attr("cue_mode", mode)

    def set_animation_speed(self, pct):
        self.set_attr("animation_speed", round(pct / 100.0, 2))

    def pick_archetype(self, _index=None):
        key = self.arch.currentData()
        self.s.archetype = key
        self.cfg["archetype"] = key
        base = ARCHETYPES.get(key)
        if base is not None:
            self.s.release = float(base)
            self.cfg["release"] = self.s.release
        self.s.sync_target()
        save_config(self.cfg)
        self.show_value()
        macro = getattr(self, "macro", None)
        if macro is not None:
            macro.sync()

    def nudge(self, d):
        # Nudge the base release by 1 ms steps; Custom so a preset no longer owns it.
        apply_release_seconds(self, round(min(2.0, max(0.05, self.s.release + d)), 3))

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
        self.hud.show_toast("SHOT TIMER  ON" if on else "SHOT TIMER  OFF", self.t["accent"] if on else self.t["muted"])

    def sync_enabled(self):
        self.on_btn.setChecked(self.s.enabled)
        self.on_btn.setText("Overlay ON" if self.s.enabled else "Overlay OFF")

    # ---------------------------------------------------------------- status
    def set_pad(self, idx):
        if XINPUT is None and not PREVIEW:
            self.pad_lbl.setText(f"{dot(BAD)} XInput missing")
        elif idx is None and not PREVIEW:
            self.pad_lbl.setText(f"{dot(WARN)} No controller")
        else:
            self.pad_lbl.setText(f"{dot(self.t['accent'])} Controller")

    def show_result(self, dur, source="hud"):
        # Hold time only until OCR flash arrives — no dial Early/Late/PERFECT.
        col = self.t["muted"]
        wait = ""
        if self.s.wants_grade_learn():
            wait = " · waiting Learn…"
        src = f" · {source}" if source and source != "hud" else ""
        self.last.setText(
            f'Last: <b style="color:{col}">{dur:.3f}s</b>{src}{wait}'
        )
        self._last_dur = dur
        self._last_source = source
        # Fused Learn owns the dial — never Adaptive/HUD nudge without a real grade.
        if self.s.wants_grade_learn():
            return
        if LEARNER.observe(self.s, self.cfg, dur, source=source or "hud"):
            save_config(self.cfg)
            self.show_value()
            i = self.arch.findData("custom")
            if i >= 0:
                self.arch.setCurrentIndex(i)
            self.learn_lbl.setText(f"{dot(self.t['accent'])} {LEARNER.note}")
        elif self.s.adaptive_learn and LEARNER.note:
            self.learn_lbl.setText(f"{dot(self.t['muted'])} {LEARNER.note}")

    def show_ocr_grade(self, grade, confidence, text=""):
        """Update Last/OCR/HUD after post-release timing-flash OCR."""
        # Only learn when a real grade arrived — failure detail strings are not OCR text.
        changed = False
        if grade:
            changed = LEARNER.observe_grade(self.s, self.cfg, grade, confidence, text=text)
        nudge = _learn_nudge_label(grade, changed)
        if grade and grade in GRADE_LABELS:
            label = GRADE_LABELS[grade]
            col = self.t["accent"] if grade == "excellent" else WARN if "slightly" in grade else (
                WARN if "early" in grade else BAD
            )
            self.ocr_lbl.setText(
                f'{dot(col)} OCR: <b style="color:{col}">{label}</b> '
                f"({confidence:.0%}) · Learn {nudge}"
                + (f" · {text}" if text and not str(text).startswith("(") else "")
            )
            dur = getattr(self, "_last_dur", None)
            if dur is not None:
                self.last.setText(
                    f'Last: <b style="color:{col}">{dur:.3f}s</b>  ·  '
                    f'<b style="color:{col}">{label}</b>  {nudge}'
                )
            self.hud.set_ocr_cue(label, nudge)
        else:
            self.ocr_lbl.setText(
                f"{dot(WARN)} OCR: no grade — tune ROI / borderless resolution"
                + (f" ({text})" if text else "")
            )
            dur = getattr(self, "_last_dur", None)
            if dur is not None:
                self.last.setText(f'Last: <b style="color:{self.t["muted"]}">{dur:.3f}s</b>  ·  OCR —')
            self.hud.set_ocr_cue("", "—")
        if changed:
            save_config(self.cfg)
            self.show_value()
            i = self.arch.findData("custom")
            if i >= 0:
                self.arch.setCurrentIndex(i)
            self.learn_lbl.setText(f"{dot(self.t['accent'])} {LEARNER.note}")
        elif self.s.wants_grade_learn() and LEARNER.note:
            self.learn_lbl.setText(f"{dot(self.t['muted'])} {LEARNER.note}")
        macro = getattr(self, "macro", None)
        if macro is not None:
            if changed:
                macro.sync()  # dial must move immediately on Early +5 / Late −5
            macro.set_last(self.last.text())
            if grade and grade in GRADE_LABELS:
                macro.ocr_grade.setText(
                    f"Grade: {GRADE_LABELS[grade]} · Learn {nudge}"
                )
            macro.refresh_status()

    # ---------------------------------------------------------------- game window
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
        choice = self.cfg.get("window_exe", "")
        g, note = find_game(choice) if IS_WIN else (None, "")
        # Clear stale non-game picks (e.g. explorer.exe) when NBA 2K is auto-preferred.
        if note == "auto" and choice:
            self.cfg["window_exe"] = ""
            save_config(self.cfg)
            i = self.win.findData("")
            if i >= 0:
                self.win.blockSignals(True)
                self.win.setCurrentIndex(i)
                self.win.blockSignals(False)
            note = ""
        self.game = g
        set_game_target(g)
        need_admin = False
        ok = self.t["accent"]
        if g:
            self.hud.place(g["rect"])
            name = g["exe"] or g["title"]
            msg = f'{dot(ok)} Attached to {name}  ·  {g["rect"][2]}×{g["rect"][3]}'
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
        if self.embedded:
            return
        if self.game:
            x, y, _, _ = self.game["rect"]
            self.move(x + 24, y + 24)

    def toggle(self):
        """Legacy standalone Panel toggle. Embedded mode is driven by Macro sheet."""
        if self.embedded:
            macro = getattr(self, "macro", None)
            if macro is not None and hasattr(macro, "set_full_open"):
                macro.set_full_open(not getattr(macro, "full_open", False))
            return
        if self.isVisible():
            self.hide()
            self.hud.set_demo(False)
            if IS_WIN and self.game:
                user32.SetForegroundWindow(self.game["hwnd"])
        else:
            self.refresh_windows()
            self.move_to_game()
            self.show()
            self.hud.set_demo(self.tab == 1)
            self.raise_()
            self.activateWindow()

    # dragging (standalone Panel only — Macro owns drag when embedded)
    def mousePressEvent(self, e):
        if self.embedded:
            e.ignore()
            return
        self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self.embedded:
            e.ignore()
            return
        if self._drag is not None:
            self.dragged = True
            self.move(e.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, e):
        if self.embedded:
            e.ignore()
            return
        self._drag = None


# --------------------------------------------------------------------------- Xbox Macro (single app window)
MACRO_COMPACT_W = 360
MACRO_EDGE_PX = 10  # right-edge grab for resize when Full settings is open


class XboxMacroBar(QWidget):
    """Single Macro window: release + ON/OFF + OCR; Full settings expand in-place."""

    def __init__(self, cfg, s, theme, panel=None):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.cfg, self.s, self.t, self.panel = cfg, s, theme, panel
        self._drag = None
        self._resize = None  # (origin_x, start_width) while edge-dragging
        self.full_open = False
        self.macro_width = _clean_macro_width(cfg.get("macro_width", 520))

        self.card = QFrame(self, objectName="card")
        self.card.setMouseTracking(True)
        self.card.setGraphicsEffect(QGraphicsDropShadowEffect(
            self.card, blurRadius=28, offset=QPoint(0, 8), color=QColor(0, 0, 0, 150)))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 18)
        outer.addWidget(self.card)
        outer.setSizeConstraint(QLayout.SetFixedSize)
        self.card.setFixedWidth(MACRO_COMPACT_W)
        v = QVBoxLayout(self.card)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("XBOX MACRO", objectName="title"))
        hdr.addStretch()
        self.full_btn = QPushButton("Full settings", objectName="pill", checkable=True)
        self.full_btn.setToolTip(
            "Expand Full settings in this window. Drag the right edge to widen; width is saved. "
            "HOME hides the whole Macro."
        )
        self.full_btn.toggled.connect(self.set_full_open)
        hdr.addWidget(self.full_btn)
        quit_btn = QPushButton("✕", objectName="close", clicked=QApplication.quit)
        quit_btn.setToolTip("Quit")
        hdr.addWidget(quit_btn)
        v.addLayout(hdr)

        v.addWidget(QLabel("OFFLINE / PRACTICE ONLY", objectName="cap"))

        row = QHBoxLayout()
        row.addWidget(QPushButton("−", objectName="round", clicked=lambda: self.nudge(-RELEASE_STEP_S)))
        self.big = BigReleaseEdit(self._commit_release, self)
        row.addWidget(self.big, 0, Qt.AlignCenter)
        row.addWidget(QLabel("s", objectName="unit"), 0, Qt.AlignBottom)
        row.addWidget(QPushButton("+", objectName="round", clicked=lambda: self.nudge(RELEASE_STEP_S)))
        v.addLayout(row)

        self.macro_btn = QPushButton(objectName="pill", checkable=True)
        self.macro_btn.setMinimumHeight(40)
        self.macro_btn.toggled.connect(self.set_macro)
        v.addWidget(self.macro_btn)

        cont_row = QHBoxLayout()
        cont_row.setSpacing(6)
        self.contested_btn = QPushButton("Contested +", objectName="pill", checkable=True)
        self.contested_btn.setToolTip(
            "Longer Auto-Release for guarded standing. Run/step-jump stick adds the same "
            f"+{int(s.motion_extra_ms)} ms automatically (change under Full settings)."
        )
        self.contested_btn.toggled.connect(self.set_contested)
        cont_row.addWidget(self.contested_btn, 1)
        v.addLayout(cont_row)
        learn_row = QHBoxLayout()
        learn_row.setSpacing(6)
        self.ocr_learn_btn = QPushButton("Learn", objectName="pill", checkable=True)
        self.ocr_learn_btn.setToolTip(
            "ONE Learn: fuse tip + OCR. Early +5 / Excellent 0 / Late −5. Late never +."
        )
        self.ocr_learn_btn.toggled.connect(self.set_ocr_learn)
        learn_row.addWidget(self.ocr_learn_btn, 1)
        v.addLayout(learn_row)
        self.learn_word_btn = self.ocr_learn_btn
        self.learn_meter_btn = self.ocr_learn_btn
        self.ocr_btn = self.ocr_learn_btn
        self.motion_hint = QLabel(objectName="hint")
        self.motion_hint.setWordWrap(True)
        v.addWidget(self.motion_hint)

        self.status = QLabel(objectName="status")
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        self.last = QLabel("Last: —", objectName="status")
        self.last.setWordWrap(True)
        v.addWidget(self.last)
        self.ocr_grade = QLabel("OCR grade: —", objectName="status")
        self.ocr_grade.setWordWrap(True)
        v.addWidget(self.ocr_grade)
        v.addWidget(QLabel("Hold shoot (X) → auto-releases at the timer via ViGEm. "
                           "HidHide ON + disable Steam Input for NBA 2K27 if shot stays held.",
                           objectName="hint", alignment=Qt.AlignCenter))

        # Embedded Full settings sheet (same window — never a second top-level).
        self.settings_sheet = QWidget()
        self.settings_sheet.hide()
        sheet_l = QVBoxLayout(self.settings_sheet)
        sheet_l.setContentsMargins(0, 4, 0, 0)
        sheet_l.setSpacing(0)
        v.addWidget(self.settings_sheet)

        self.apply_theme()
        self.sync()

    def attach_panel(self, panel):
        """Host Full settings inside this Macro window."""
        self.panel = panel
        panel.macro = self
        lay = self.settings_sheet.layout()
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
        lay.addWidget(panel)
        panel.hide()
        self.set_full_open(False)

    def set_last(self, html):
        self.last.setText(html or "Last: —")

    def apply_theme(self):
        self.setStyleSheet(build_qss(self.t))
        if self.panel is not None:
            self.panel.apply_theme()

    def sync(self):
        self.big.show_seconds(self.s.target_s)
        on = self.s.xbox_macro
        self.macro_btn.blockSignals(True)
        self.macro_btn.setChecked(on)
        self.macro_btn.setText("Xbox Macro  ON" if on else "Xbox Macro  OFF")
        self.macro_btn.blockSignals(False)
        extra = int(getattr(self.s, "motion_extra_ms", 140))
        contested = bool(getattr(self.s, "contested_hold", False))
        self.contested_btn.blockSignals(True)
        self.contested_btn.setChecked(contested)
        # Keep button short so Contested / OCR never clip each other; ms lives in the hint.
        self.contested_btn.setText("Contested +" if not contested else "Contested ON")
        self.contested_btn.blockSignals(False)
        learn_on = bool(getattr(self.s, "ocr_learn", False) or self.s.wants_grade_learn())
        self.ocr_learn_btn.blockSignals(True)
        self.ocr_learn_btn.setChecked(learn_on)
        self.ocr_learn_btn.setText("Learn ON" if learn_on else "Learn")
        self.ocr_learn_btn.blockSignals(False)
        if contested:
            self.motion_hint.setText(
                f"Contested hold +{extra} ms · stick/run also +{extra} ms · standing base unchanged"
            )
        else:
            self.motion_hint.setText(
                f"Stick/run auto +{extra} ms · Contested off · standing base unchanged"
            )
        if TIMING_OCR.last_label:
            self.ocr_grade.setText(
                f"Grade: {TIMING_OCR.last_label} ({TIMING_OCR.last_conf:.0%})"
            )
        elif learn_on:
            self.ocr_grade.setText(f"Grade: — · {TIMING_OCR.detail}")
        else:
            self.ocr_grade.setText("Grade: — (Learn off)")
        self.refresh_status()

    def _commit_release(self, seconds):
        apply_release_seconds(self, seconds)

    def refresh_status(self):
        st, detail, active, hh = FEEDER.snapshot()
        pad, _ = read_buttons(FEEDER.virtual_slots if active else frozenset())
        bits = []
        if pad is not None:
            bits.append(f"{dot(self.t['accent'])} Controller #{pad}")
        else:
            bits.append(f"{dot(WARN)} No Xbox controller")
        if self.s.xbox_macro or self.s.auto_release:
            col = self.t["accent"] if st in ("ready", "mirroring") else WARN if st == "off" else BAD
            bits.append(f"{dot(col)} Feeder: {detail or st}")
            bits.append(f"{dot(self.t['accent'] if hh else WARN)} HidHide: "
                        + ("found" if hh else "not found — install for reliable pad hide"))
            # Whitelisted Macro always sees physical+ViGEm when cloak works; that is expected.
            # Warn only when HidHide is missing (game would also see both) or no pad at all.
            pads = connected_pad_slots()
            if len(pads) >= 2 and FEEDER.active and not hh:
                bits.append(
                    f"{dot(BAD)} Dual pad ({len(pads)} XInput) — game likely still sees physical X. "
                    f"Install/enable HidHide cloak, keep Steam Input OFF, restart NBA2K27."
                )
            elif not pads:
                bits.append(f"{dot(WARN)} No pad visible — plug in controller (reboot if Device Manager says pending).")
        mode = getattr(self.s, "cue_mode", "timer")
        bits.append(f"{dot(self.t['accent'])} Cue: {mode}"
                    + (" · adaptive ON" if getattr(self.s, "adaptive_learn", False) else " · adaptive off")
                    + (" · Learn ON" if self.s.wants_grade_learn() else " · Learn off"))
        extra = int(getattr(self.s, "motion_extra_ms", 140))
        if getattr(self.s, "contested_hold", False):
            bits.append(f"{dot(self.t['accent'])} Contested hold +{extra} ms")
        else:
            bits.append(f"{dot(self.t['muted'])} Motion/stick +{extra} ms (Contested off)")
        if self.s.uses_meter_cue() and METER_CUE.detail:
            bits.append(f"{dot(self.t['muted'])} Meter: {METER_CUE.detail}")
        if self.s.wants_grade_learn() and TIMING_OCR.detail:
            bits.append(f"{dot(self.t['muted'])} Grade: {TIMING_OCR.detail}")
        if remote_play_running():
            bits.append(
                f"{dot(WARN)} Xbox PC app running — this setup targets local Steam NBA2K27.exe, "
                f"not cloud/Remote Play input."
            )
        self.status.setText("<br>".join(bits))

    def set_macro(self, on):
        self.s.xbox_macro = bool(on)
        self.cfg["xbox_macro"] = self.s.xbox_macro
        self.s.sync_feeder()
        save_config(self.cfg)
        self.sync()
        if self.panel is not None and hasattr(self.panel, "auto_btn"):
            pass

    def set_contested(self, on):
        self.s.contested_hold = bool(on)
        self.cfg["contested_hold"] = self.s.contested_hold
        save_config(self.cfg)
        self.sync()
        if self.panel is not None and hasattr(self.panel, "contested_btn"):
            self.panel.contested_btn.blockSignals(True)
            self.panel.contested_btn.setChecked(self.s.contested_hold)
            self.panel.contested_btn.blockSignals(False)

    def set_ocr_learn(self, on):
        """ONE Learn ON — fuse Word+Meter. Late always −5."""
        on = bool(on)
        self.s.ocr_learn = on
        self.s.learn_word = on
        self.s.learn_meter = on
        self.cfg["ocr_learn"] = on
        self.cfg["learn_word"] = on
        self.cfg["learn_meter"] = on
        if on:
            self.s.adaptive_learn = False
            self.cfg["adaptive_learn"] = False
            if self.panel is not None and hasattr(self.panel, "learn_btn"):
                self.panel.learn_btn.blockSignals(True)
                self.panel.learn_btn.setChecked(False)
                self.panel.learn_btn.blockSignals(False)
        save_config(self.cfg)
        self.sync()
        if self.panel is not None:
            btn = getattr(self.panel, "ocr_learn_btn", None) or getattr(self.panel, "ocr_btn", None)
            if btn is not None:
                btn.blockSignals(True)
                btn.setChecked(on)
                btn.blockSignals(False)

    def set_learn_word(self, on):
        self.set_ocr_learn(on)

    def set_learn_meter(self, on):
        self.set_ocr_learn(on)

    def nudge(self, d):
        apply_release_seconds(self, round(min(2.0, max(0.05, self.s.release + d)), 3))

    def set_full_open(self, on):
        """Expand / collapse Full settings sheet inside this Macro window."""
        on = bool(on)
        self.full_open = on
        self.full_btn.blockSignals(True)
        self.full_btn.setChecked(on)
        self.full_btn.setText("Hide settings" if on else "Full settings")
        self.full_btn.blockSignals(False)
        self.settings_sheet.setVisible(on)
        if self.panel is not None:
            self.panel.setVisible(on)
            if on:
                self.panel.refresh_windows()
                self.panel.hud.set_demo(self.panel.tab == 1)
            else:
                self.panel.hud.set_demo(False)
        self.apply_card_width(self.macro_width if on else MACRO_COMPACT_W, persist=False)
        self.setCursor(Qt.ArrowCursor)

    def apply_card_width(self, width, persist=False):
        """Set Macro (+ embedded settings) card width. Persist when Full settings is open."""
        if self.full_open:
            width = _clean_macro_width(width)
            self.macro_width = width
        else:
            width = MACRO_COMPACT_W
        self.card.setFixedWidth(width)
        # Macro card pads 16px each side — wrapping labels must use that inner width.
        text_w = max(200, width - 32)
        for lab in (self.status, self.last, self.ocr_grade, self.motion_hint):
            lab.setWordWrap(True)
            lab.setMinimumWidth(0)
            lab.setMaximumWidth(text_w)
        if self.panel is not None and hasattr(self.panel, "apply_content_width"):
            # Nested SETTINGS card fills Macro content width (not width-8 overflow).
            self.panel.apply_content_width(max(280, width - 32))
        elif self.panel is not None and getattr(self.panel, "card", None) is not None:
            self.panel.card.setFixedWidth(max(280, width - 32))
            self.panel.adjustSize()
        self.adjustSize()
        if persist and self.full_open:
            self.cfg["macro_width"] = self.macro_width
            save_config(self.cfg)

    def open_full(self):
        self.set_full_open(True)

    def place_near_game(self):
        if self.panel is not None and self.panel.game:
            x, y, _, _ = self.panel.game["rect"]
            self.move(x + 24, y + 120)

    def _near_right_edge(self, pos):
        """True when cursor is on the right resize grip (Full settings only)."""
        if not self.full_open:
            return False
        # pos is widget-local; card sits inside outer margins.
        card_geo = self.card.geometry()
        return (card_geo.right() - MACRO_EDGE_PX <= pos.x() <= card_geo.right() + 4
                and card_geo.top() <= pos.y() <= card_geo.bottom())

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and self._near_right_edge(e.position().toPoint()):
            self._resize = (e.globalPosition().x(), self.card.width())
            self._drag = None
            self.setCursor(Qt.SizeHorCursor)
            return
        self._resize = None
        self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._resize is not None:
            origin_x, start_w = self._resize
            dx = int(e.globalPosition().x() - origin_x)
            self.apply_card_width(start_w + dx, persist=False)
            self.setCursor(Qt.SizeHorCursor)
            return
        if self._drag is not None:
            self.move(e.globalPosition().toPoint() - self._drag)
            return
        if self._near_right_edge(e.position().toPoint()):
            self.setCursor(Qt.SizeHorCursor)
        else:
            self.setCursor(Qt.ArrowCursor)

    def mouseReleaseEvent(self, e):
        if self._resize is not None:
            self.apply_card_width(self.card.width(), persist=True)
            self._resize = None
            self.setCursor(Qt.ArrowCursor)
            return
        self._drag = None


# --------------------------------------------------------------------------- app
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Shot Timer HUD for NBA 2K27")
    p.add_argument("--xbox-macro", action="store_true",
                   help="Start with Xbox Macro ON (single Macro window; Full settings expand in-place)")
    return p.parse_args(argv)


def main(argv=None):
    if not IS_WIN and not PREVIEW:
        sys.exit("Shot Timer runs on Windows.")
    args = parse_args([] if PREVIEW else (argv if argv is not None else sys.argv[1:]))
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    cfg = load_config()
    if args.xbox_macro:
        cfg["xbox_macro"] = True
    s = Settings(cfg)
    theme = clean_theme(cfg.get("theme"))
    hud = Hud(s, theme)
    # One top-level Macro window; Full settings are an embedded sheet (not a second window).
    macro = XboxMacroBar(cfg, s, theme, panel=None)
    panel = Panel(cfg, s, hud, theme, parent=macro.settings_sheet, embedded=True)
    macro.attach_panel(panel)
    timer = Timer(s)

    def hide_settings_chrome():
        if macro.isVisible():
            macro.hide()
            hud.set_demo(False)
        if IS_WIN and panel.game:
            user32.SetForegroundWindow(panel.game["hwnd"])

    def show_settings_chrome():
        panel.refresh_windows()
        macro.place_near_game()
        macro.show()
        macro.raise_()

    def toggle_settings_chrome():
        """HOME: hide/show the single Macro window."""
        if macro.isVisible():
            hide_settings_chrome()
        else:
            show_settings_chrome()

    def pump():
        try:
            while True:
                kind, val = timer.events.get_nowait()
                if kind == "toggle":
                    toggle_settings_chrome()
                elif kind == "enable":
                    panel.set_enabled(not s.enabled)
                elif kind == "pad":
                    panel.set_pad(val)
                    macro.refresh_status()
                elif kind == "feeder":
                    macro.refresh_status()
                elif kind == "press":
                    hud.on_press(val)
                elif kind == "cue":
                    hud.on_cue(val)
                elif kind == "release":
                    if isinstance(val, tuple):
                        dur, source = val[0], (val[1] if len(val) > 1 else "hud")
                    else:
                        dur, source = val, "hud"
                    hud.on_release(dur)
                    panel.show_result(dur, source=source)
                    macro.set_last(panel.last.text())
                elif kind == "ocr_grade":
                    if isinstance(val, tuple):
                        grade = val[0] if len(val) > 0 else None
                        conf = float(val[1]) if len(val) > 1 else 0.0
                        text = val[2] if len(val) > 2 else ""
                    else:
                        grade, conf, text = None, 0.0, ""
                    panel.show_ocr_grade(grade, conf, text)
                    if TIMING_OCR.last_label:
                        macro.ocr_grade.setText(
                            f"OCR grade: {TIMING_OCR.last_label} ({TIMING_OCR.last_conf:.0%})"
                        )
                    else:
                        macro.ocr_grade.setText(
                            f"OCR grade: — ({text or TIMING_OCR.detail})"
                        )
        except queue.Empty:
            pass

    def refresh_macro():
        macro.apply_theme()
        macro.sync()

    QTimer(app, interval=4, timeout=pump).start()
    QTimer(app, interval=750, timeout=panel.track).start()
    QTimer(app, interval=1000, timeout=refresh_macro).start()
    hud.show()
    macro.show()
    panel.track()
    QTimer.singleShot(200, macro.place_near_game)
    if PREVIEW:
        return preview(app, panel, hud, macro)
    timer.start()
    app.aboutToQuit.connect(lambda: (setattr(timer, "running", False),
                                     FEEDER.set_wanted(False), save_config(cfg)))
    sys.exit(app.exec())


def preview(app, panel, hud, macro=None):
    """Save screenshots of the panel and the meter (design review only)."""
    out = PREVIEW
    panel.show_result(0.428)
    hud.place((0, 0, 700, 200))
    hud.t["meter_y"] = 30
    app.processEvents()
    panel.grab().save(os.path.join(out, "panel.png"))
    panel.set_tab(1)
    hud.set_demo(True)
    app.processEvents()
    panel.grab().save(os.path.join(out, "panel_theme.png"))
    hud.grab().save(os.path.join(out, "meter_result.png"))
    if macro is not None:
        macro.sync()
        app.processEvents()
        macro.grab().save(os.path.join(out, "xbox_macro.png"))


if __name__ == "__main__":
    main()
