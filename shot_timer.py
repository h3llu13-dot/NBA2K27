"""
Shot Timer Overlay  (step 1)

A practice aid for jump-shot timing. You enter a release time (for example 0.41 s).
When you press your shoot button, the app starts a timer and gives you a cue
(a screen flash and/or a click sound) at that moment, so you know when to let go.

It only READS your controller. It never presses, holds or releases any button.

Requirements: Windows 10/11, Python 3.9+ (tkinter and winsound ship with Python),
an XInput controller (Xbox controller, or a PlayStation pad through Steam Input/DS4Windows).
Run the game in Borderless / Windowed mode so the overlay can draw on top.
"""

import ctypes
import json
import math
import os
import queue
import struct
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk

if sys.platform != "win32":
    sys.exit("This app runs on Windows only.")

import winsound  # noqa: E402

# Next to the .exe when built with PyInstaller, next to the script otherwise
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CONFIG_PATH = os.path.join(APP_DIR, "shot_timer_config.json")

# --------------------------------------------------------------------------- XInput
BUTTONS = {
    "X": 0x4000, "A": 0x1000, "B": 0x2000, "Y": 0x8000,
    "RB": 0x0200, "LB": 0x0100,
}


class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_ushort),
        ("bLeftTrigger", ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte),
        ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short),
        ("sThumbRX", ctypes.c_short),
        ("sThumbRY", ctypes.c_short),
    ]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", XINPUT_GAMEPAD)]


def load_xinput():
    for name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
        try:
            return getattr(ctypes.windll, name)
        except OSError:
            continue
    return None


XINPUT = load_xinput()


def read_buttons():
    """Return (pad_index, wButtons) for the first connected pad, or (None, 0)."""
    if XINPUT is None:
        return None, 0
    state = XINPUT_STATE()
    for i in range(4):
        if XINPUT.XInputGetState(i, ctypes.byref(state)) == 0:
            return i, state.Gamepad.wButtons
    return None, 0


# --------------------------------------------------------------------------- config
DEFAULT_CONFIG = {
    "profiles": {"Default": 0.41},
    "active": "Default",
    "button": "X",
    "offset_ms": 0,
    "sound": True,
    "flash": True,
}


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        merged = dict(DEFAULT_CONFIG)
        merged.update(cfg)
        if not merged["profiles"]:
            merged["profiles"] = dict(DEFAULT_CONFIG["profiles"])
        if merged["active"] not in merged["profiles"]:
            merged["active"] = next(iter(merged["profiles"]))
        return merged
    except (OSError, ValueError):
        return json.loads(json.dumps(DEFAULT_CONFIG))


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------------- sound
def make_click_wav():
    """Write a short 1.5 kHz click to a temp WAV and return its path."""
    rate, dur, freq = 44100, 0.045, 1500
    n = int(rate * dur)
    frames = bytearray()
    for i in range(n):
        env = 1.0 - i / n
        frames += struct.pack("<h", int(26000 * env * math.sin(2 * math.pi * freq * i / rate)))
    header = b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(frames))
    path = os.path.join(tempfile.gettempdir(), "shot_timer_click.wav")
    with open(path, "wb") as f:
        f.write(header + frames)
    return path


CLICK_WAV = make_click_wav()


def play_click():
    winsound.PlaySound(CLICK_WAV, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)


# --------------------------------------------------------------------------- timing thread
class Timer(threading.Thread):
    """Polls the controller about every 1 ms and fires the cue at press + target."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app
        self.events = queue.Queue()
        self.running = True

    def run(self):
        winmm = ctypes.windll.winmm
        winmm.timeBeginPeriod(1)  # 1 ms sleep resolution
        try:
            held = False
            pressed_at = 0.0
            fired = False
            last_pad = "init"
            home_down = False
            while self.running:
                # HOME key toggles the adjust panel (read only, nothing is sent to the game)
                h = bool(ctypes.windll.user32.GetAsyncKeyState(VK_HOME) & 0x8000)
                if h and not home_down:
                    self.events.put(("toggle", None))
                home_down = h

                pad, buttons = read_buttons()
                if pad != last_pad:
                    self.events.put(("pad", pad))
                    last_pad = pad
                mask = BUTTONS.get(self.app.button, BUTTONS["X"])
                down = bool(buttons & mask)
                now = time.perf_counter()

                if down and not held:
                    held, pressed_at, fired = True, now, False
                    self.events.put(("press", None))
                elif held and down and not fired:
                    cue_at = self.app.target_s - self.app.offset_ms / 1000.0
                    if now - pressed_at >= cue_at:
                        fired = True
                        if self.app.sound:
                            play_click()
                        self.events.put(("cue", None))
                elif held and not down:
                    held = False
                    self.events.put(("release", now - pressed_at))
                time.sleep(0.001)
        finally:
            winmm.timeEndPeriod(1)


# --------------------------------------------------------------------------- game window
VK_HOME = 0x24
GAME_TITLE_HINTS = ("NBA 2K27", "NBA2K27", "NBA 2K")


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def find_game_window():
    """Return (hwnd, (left, top, width, height)) of a visible window whose title
    contains a 2K title hint, or (None, None). Only looks at window titles and positions."""
    user32 = ctypes.windll.user32
    found = []
    EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value
            if any(h.lower() in title.lower() for h in GAME_TITLE_HINTS) and "shot timer" not in title.lower():
                found.append(hwnd)
                return False
        return True

    user32.EnumWindows(EnumProc(cb), 0)
    if not found:
        return None, None
    r = RECT()
    user32.GetWindowRect(ctypes.c_void_p(found[0]), ctypes.byref(r))
    if r.right - r.left < 200 or user32.IsIconic(ctypes.c_void_p(found[0])):
        return None, None
    return found[0], (r.left, r.top, r.right - r.left, r.bottom - r.top)


# --------------------------------------------------------------------------- flash overlay
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080


def make_click_through(win):
    win.update_idletasks()
    hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
    style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
    ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)


class Flash(tk.Toplevel):
    """A bar near the centre of the screen that turns green at the cue. Clicks pass through it."""

    def __init__(self, master):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.0)
        w, h = 260, 26
        sx, sy = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{w}x{h}+{(sx - w) // 2}+{int(sy * 0.62)}")
        self.configure(bg="#18e05a")
        make_click_through(self)
        self._hide_job = None
        self._w, self._h = w, h

    def place_on(self, rect):
        """Centre the bar horizontally on the game window, a bit below the middle."""
        left, top, width, height = rect
        x = left + (width - self._w) // 2
        y = top + int(height * 0.62)
        self.geometry(f"{self._w}x{self._h}+{x}+{y}")

    def show(self, color="#18e05a", ms=140):
        self.configure(bg=color)
        self.attributes("-alpha", 0.9)
        if self._hide_job:
            self.after_cancel(self._hide_job)
        self._hide_job = self.after(ms, lambda: self.attributes("-alpha", 0.0))


# --------------------------------------------------------------------------- control panel
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.title("Shot Timer")
        self.overrideredirect(True)          # no title bar: it sits on the game like an in-game panel
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.93)
        self.resizable(False, False)
        self.panel_visible = True
        self.game_hwnd = None
        self.game_rect = None

        # values read by the timing thread (plain attributes, set from the UI thread)
        self.target_s = self.cfg["profiles"][self.cfg["active"]]
        self.offset_ms = self.cfg["offset_ms"]
        self.button = self.cfg["button"]
        self.sound = self.cfg["sound"]
        self.flash_on = self.cfg["flash"]

        self._build_ui()
        self.flash = Flash(self)
        self.timer = Timer(self)
        self.timer.start()
        self.after(4, self._pump)
        self.after(100, self._track_game)
        self.protocol("WM_DELETE_WINDOW", self._quit)

    # ---- UI
    def _build_ui(self):
        pad = {"padx": 6, "pady": 3}
        f = ttk.Frame(self, padding=8)
        f.grid()

        ttk.Label(f, text="Jumper profile").grid(row=0, column=0, sticky="w", **pad)
        self.profile_var = tk.StringVar(value=self.cfg["active"])
        self.profile_box = ttk.Combobox(f, textvariable=self.profile_var, width=18,
                                        values=list(self.cfg["profiles"]))
        self.profile_box.grid(row=0, column=1, columnspan=2, sticky="we", **pad)
        self.profile_box.bind("<<ComboboxSelected>>", lambda e: self._select_profile())

        ttk.Label(f, text="Release time (s)").grid(row=1, column=0, sticky="w", **pad)
        self.release_var = tk.StringVar(value=f"{self.target_s:.3f}".rstrip("0").rstrip("."))
        rf = ttk.Frame(f)
        rf.grid(row=1, column=1, sticky="w", **pad)
        ttk.Button(rf, text="-", width=2, command=lambda: self._nudge(-0.005)).pack(side="left")
        e = ttk.Entry(rf, textvariable=self.release_var, width=7, justify="center")
        e.pack(side="left", padx=2)
        ttk.Button(rf, text="+", width=2, command=lambda: self._nudge(0.005)).pack(side="left")
        e.bind("<Return>", lambda ev: self._apply())
        ttk.Button(f, text="Save profile", command=self._save_profile).grid(row=1, column=2, **pad)

        ttk.Label(f, text="Lag offset (ms)").grid(row=2, column=0, sticky="w", **pad)
        self.offset_var = tk.StringVar(value=str(self.offset_ms))
        o = ttk.Entry(f, textvariable=self.offset_var, width=8)
        o.grid(row=2, column=1, sticky="w", **pad)
        o.bind("<Return>", lambda ev: self._apply())
        ttk.Button(f, text="Delete profile", command=self._delete_profile).grid(row=2, column=2, **pad)

        ttk.Label(f, text="Shoot button").grid(row=3, column=0, sticky="w", **pad)
        self.button_var = tk.StringVar(value=self.button)
        b = ttk.Combobox(f, textvariable=self.button_var, values=list(BUTTONS), width=6, state="readonly")
        b.grid(row=3, column=1, sticky="w", **pad)
        b.bind("<<ComboboxSelected>>", lambda ev: self._apply())

        self.sound_var = tk.BooleanVar(value=self.sound)
        self.flash_var = tk.BooleanVar(value=self.flash_on)
        ttk.Checkbutton(f, text="Sound", variable=self.sound_var, command=self._apply).grid(row=4, column=0, sticky="w", **pad)
        ttk.Checkbutton(f, text="Flash", variable=self.flash_var, command=self._apply).grid(row=4, column=1, sticky="w", **pad)
        ttk.Button(f, text="Test cue", command=self._test_cue).grid(row=4, column=2, **pad)

        ttk.Separator(f).grid(row=5, column=0, columnspan=3, sticky="we", pady=6)
        self.pad_label = ttk.Label(f, text="Controller: looking...")
        self.pad_label.grid(row=6, column=0, columnspan=3, sticky="w", **pad)
        self.last_label = ttk.Label(f, text="Last release: -", font=("Segoe UI", 11, "bold"))
        self.last_label.grid(row=7, column=0, columnspan=3, sticky="w", **pad)
        self.status = ttk.Label(f, text="", foreground="#b00")
        self.status.grid(row=8, column=0, columnspan=3, sticky="w", **pad)
        self.game_label = ttk.Label(f, text="Game window: looking...")
        self.game_label.grid(row=9, column=0, columnspan=3, sticky="w", **pad)
        ttk.Label(f, text="HOME shows / hides this panel", foreground="#666").grid(
            row=10, column=0, columnspan=2, sticky="w", **pad)
        ttk.Button(f, text="Quit", command=self._quit).grid(row=10, column=2, **pad)

        # drag the panel by any empty area
        f.bind("<ButtonPress-1>", self._drag_start)
        f.bind("<B1-Motion>", self._drag_move)
        self._dragged = False

    # ---- overlay behaviour
    def _drag_start(self, ev):
        self._dx, self._dy = ev.x_root - self.winfo_x(), ev.y_root - self.winfo_y()

    def _drag_move(self, ev):
        self._dragged = True
        self.geometry(f"+{ev.x_root - self._dx}+{ev.y_root - self._dy}")

    def _place_panel(self):
        if self.game_rect and not self._dragged:
            left, top, _, _ = self.game_rect
            self.geometry(f"+{left + 24}+{top + 48}")

    def _track_game(self):
        """Follow the game window: keep the cue bar and panel positioned on it."""
        hwnd, rect = find_game_window()
        if rect != self.game_rect or hwnd != self.game_hwnd:
            self.game_hwnd, self.game_rect = hwnd, rect
            if rect:
                self.flash.place_on(rect)
                self._place_panel()
                self.game_label.config(text="Game window: attached")
            else:
                self.game_label.config(text="Game window: not found (using screen centre)")
        self.after(500, self._track_game)

    def toggle_panel(self):
        if self.panel_visible:
            self._apply()
            self.withdraw()
            self.panel_visible = False
            if self.game_hwnd:  # hand focus back to the game
                ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(self.game_hwnd))
        else:
            self.deiconify()
            self._place_panel()
            self.lift()
            self.attributes("-topmost", True)
            self.focus_force()
            self.panel_visible = True

    def _nudge(self, delta):
        parsed = self._parse()
        if parsed is None:
            return
        self.release_var.set(f"{max(0.05, parsed[0] + delta):.3f}".rstrip("0").rstrip("."))
        self._apply()

    # ---- actions
    def _parse(self):
        try:
            t = float(self.release_var.get().replace(",", "."))
            off = int(float(self.offset_var.get() or 0))
        except ValueError:
            self.status.config(text="Release time and offset must be numbers.", foreground="#b00")
            return None
        if not 0.05 <= t <= 2.0:
            self.status.config(text="Release time should be between 0.05 and 2.0 s.", foreground="#b00")
            return None
        if not -300 <= off <= 300:
            self.status.config(text="Offset should be between -300 and 300 ms.", foreground="#b00")
            return None
        self.status.config(text="")
        return t, off

    def _apply(self):
        parsed = self._parse()
        if parsed is None:
            return
        self.target_s, self.offset_ms = parsed
        self.cfg["profiles"][self.cfg["active"]] = self.target_s  # keep the active jumper in sync
        self.button = self.button_var.get()
        self.sound = self.sound_var.get()
        self.flash_on = self.flash_var.get()
        self.cfg.update(offset_ms=self.offset_ms, button=self.button,
                        sound=self.sound, flash=self.flash_on)
        save_config(self.cfg)

    def _save_profile(self):
        parsed = self._parse()
        if parsed is None:
            return
        name = self.profile_var.get().strip() or "Default"
        self.cfg["profiles"][name] = parsed[0]
        self.cfg["active"] = name
        self.profile_box.config(values=list(self.cfg["profiles"]))
        self._apply()
        self.status.config(text=f"Saved '{name}' = {parsed[0]} s", foreground="#080")

    def _delete_profile(self):
        name = self.profile_var.get().strip()
        if name in self.cfg["profiles"] and len(self.cfg["profiles"]) > 1:
            del self.cfg["profiles"][name]
            self.cfg["active"] = next(iter(self.cfg["profiles"]))
            self.profile_var.set(self.cfg["active"])
            self.profile_box.config(values=list(self.cfg["profiles"]))
            self._select_profile()

    def _select_profile(self):
        name = self.profile_var.get()
        if name in self.cfg["profiles"]:
            self.cfg["active"] = name
            self.release_var.set(str(self.cfg["profiles"][name]))
            self._apply()

    def _test_cue(self):
        if self.sound_var.get():
            play_click()
        if self.flash_var.get():
            self.flash.show()

    # ---- events from the timing thread
    def _pump(self):
        try:
            while True:
                kind, val = self.timer.events.get_nowait()
                if kind == "toggle":
                    self.toggle_panel()
                elif kind == "cue" and self.flash_on:
                    self.flash.show()
                elif kind == "release":
                    diff_ms = (val - self.target_s) * 1000
                    word = "late" if diff_ms > 0 else "early"
                    color = "#080" if abs(diff_ms) <= 15 else ("#b60" if abs(diff_ms) <= 40 else "#b00")
                    self.last_label.config(
                        text=f"Last release: {val:.3f} s  ({abs(diff_ms):.0f} ms {word})", foreground=color)
                elif kind == "pad":
                    if XINPUT is None:
                        self.pad_label.config(text="Controller: XInput not available on this PC")
                    elif val is None:
                        self.pad_label.config(text="Controller: none found (plug one in)")
                    else:
                        self.pad_label.config(text=f"Controller: connected (slot {val + 1})")
        except queue.Empty:
            pass
        self.after(4, self._pump)

    def _quit(self):
        self.timer.running = False
        self._apply()
        self.destroy()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()
