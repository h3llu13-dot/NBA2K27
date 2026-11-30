# Shot Timer HUD for NBA 2K27

A practice aid for jump-shot timing. Set your release time (say 0.410 s). When you press shoot, an animated meter appears over the game and fills toward your release point. It flashes green with a click right at that moment. When you let go it shows your actual release and how many ms early or late you were.

![Panel](docs/panel.png) ![Theme editor](docs/theme.png)
![Meter](docs/meter.png)

It does not read game memory or inject into the game process. By default it only reads your controller and the HOME / END keys. Optional **meter cue** watches on-screen timing-green pixels via window capture (still no memory reads).

Optional **Auto-Release** and the standalone **Xbox Macro** are **offline / practice only**. When enabled they mirror your Xbox pad through a ViGEm virtual controller and clear the shoot button at your release time (keyboard KEYUP is a fallback). Do not use them in online competitive play — they may violate game ToS.

## Download
Get **ShotTimer.exe** from the [latest release](https://github.com/h3llu13-dot/NBA2K27/releases/tag/latest) and double-click it. Windows SmartScreen may warn because the exe isn't signed: click "More info" then "Run anyway". Every push to `main` rebuilds it.

## In game
- Run NBA 2K27 in **Borderless** or **Windowed** mode. A separate overlay can't draw over exclusive fullscreen.
- The app finds the game and lays a transparent, click-through layer exactly over it. The layer follows the window if it moves or resizes.
- Auto-detect matches any process or window title containing "NBA2K", "NBA 2K" or "2K27", including a minimized game.
- If it still says "not found", pick the game from the **Game window** list (↻ refreshes it). The list shows every open window. Your choice is remembered.
- If the game runs as administrator, Shot Timer shows **Restart as admin**. Without it, Windows can block the HOME key while the game has focus.
- **END** turns the overlay on and off without opening the panel (a small ON / OFF badge shows over the game).
- **HOME** hides or shows the **single Macro window** (Full settings expand in-place — not a second window). Hiding hands focus back to the game. Drag the Macro to move it.
- **Xbox Macro** is the primary UI (release time + ON/OFF + OCR + feeder). **Full settings** opens as a sheet inside the same window. Launch with `ShotTimer.exe --xbox-macro` (or `run_xbox_macro.bat` / `pythonw shot_timer.py --xbox-macro`; no black console with `pythonw` / the bat).

## Auto-Release / Xbox Macro setup (practice)
1. Install **[ViGEmBus](https://github.com/nefarius/ViGEmBus/releases)** (required for pad auto-release).
2. Install **[HidHide](https://github.com/nefarius/HidHide/releases)** (strongly recommended). Hide your physical Xbox controller from the game / Xbox Remote Play client, and whitelist the apps that must still read the pad: a built `ShotTimer.exe`, or both the project `.venv\Scripts\python.exe` / `pythonw.exe` **and** the real interpreter they launch (on this machine the uv home under `%AppData%\Roaming\uv\python\…\python.exe` / `pythonw.exe`). Cloak ON + physical HID hidden; do not hide the ViGEm virtual pad.
3. Start Shot Timer **before** the game or Remote Play session, turn **Xbox Macro** (or Auto-Release) ON, then hold shoot — at your timer the virtual pad releases shoot even if your finger is still down.
4. Without HidHide, the game may see both pads and ignore the virtual release.
5. **Steam:** After enabling HidHide cloak, fully restart Steam + NBA 2K27. In Steam → NBA 2K27 → Properties → Controller, set **Disable Steam Input** so Steam does not keep feeding the physical pad into the game.

## Settings
- **Release time**: the big number (live cue target after animation speed). **−** / **+** step the base release by **1 ms** (0.001 s). Click the number to type a value (seconds, or e.g. `350` for 0.350 s).
- **Archetype**: Custom, Catch & Shoot (0.35s), Tall Forward (0.45s), or Medium Wing (0.40s). Presets set the base release; nudging switches back to Custom.
- **Animation speed**: multiplies base release (100% = as set). Use this to match jumper animation speed.
- **Shoot button**: X (2K default on Xbox), A, B, Y, RB or LB. PlayStation pads work through Steam Input or DS4Windows for the HUD; pad Auto-Release targets Xbox / XInput via ViGEm.
- **Tap filter** (default 120 ms): the meter only appears once the shoot button is held this long, so quick taps like steals or passes don't trigger it. Timing still counts from the moment you pressed.
- **Lag offset**: fires the cue earlier by this many ms to make up for sound or display delay.
- **Sound / Flash**: which cues to use. **Test** plays a demo.
- **Auto-Release** (off by default): **offline / practice only.** At the cue, clears shoot on the ViGEm virtual pad and sends a keyboard KEYUP for **KB SHOOT**.
- **Cue source**: **Timer** (default open-loop), **Meter** (screen-pixel green watch), or **Both** (whichever fires first). No game memory.
- **Adaptive Learn** (off by default): when explicitly ON, nudges release only from **manual** early/late feedback (never from Auto timer/meter cues, never below 0.20s). Leave OFF until in-game ViGEm release works.
- **Learn Word / Learn Meter** (both off by default; test each alone): after Auto-Release, nudge hold **±5 ms**/shot. Word = OCR flash text only (Early +5 / Late −5 / Excellent 0; hue never invents direction). Meter = **2K in-game curved shot-meter tip** vs green (under→Early, in→Excellent, past→Late) — **not** the Macro overlay bar. Feedback only — never the release trigger. Tune `ocr_roi` if Word grades miss.
- **Xbox Macro** window: pad feeder + Learn Word/Meter + last grade; Full settings in the same window (default wider; drag the right edge to resize — width saved).
- Meter result colours: green within 15 ms, orange within 40 ms, red beyond.

## Theme editor
Open the **THEME** tab in the panel. While it's open, a sample meter stays on screen so you can see every change live.
- **Colors**: accent, panel, text, labels, meter fill, green zone and meter box. Click a swatch to pick a color.
- **Look & layout**: panel opacity, corner radius, font size, meter width, height and position, meter box opacity, and font.
- **Save / Load**: type a name and press Save. Themes are stored as JSON in a `themes` folder next to the exe, so you can share them: drop someone's `.json` in that folder and Load it.
- **Reset to default** brings back the original look.

Settings and the current theme save to `shot_timer_config.json` next to the exe.

## Run from source
```bash
pip install -r requirements.txt
pythonw shot_timer.py              # full panel + Xbox Macro strip (no console)
pythonw shot_timer.py --xbox-macro # compact macro path (HOME hides/shows strip + panel together)
```
On Windows, prefer `pythonw` (or `run_xbox_macro.bat` after creating a `.venv`) so a black console window does not appear. `python shot_timer.py` still works but shows a console.

```bat
run_xbox_macro.bat
```

Windows only for live overlay / ViGEm. ViGEmBus must be installed for pad Auto-Release.
