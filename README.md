# Shot Timer HUD for NBA 2K27

A practice aid for jump-shot timing. Set your release time (say 0.410 s). When you press shoot, an animated meter appears over the game and fills toward your release point. It flashes green with a click right at that moment. When you let go it shows your actual release and how many ms early or late you were.

![Panel](docs/panel.png)
![Meter](docs/meter.png)

It reads your controller and the HOME key only. It does not read game memory, inject into the game, or press buttons for you.

## Download
Get **ShotTimer.exe** from the [latest release](https://github.com/h3llu13-dot/NBA2K27/releases/tag/latest) and double-click it. Windows SmartScreen may warn because the exe isn't signed: click "More info" then "Run anyway". Every push to `main` rebuilds it.

## In game
- Run NBA 2K27 in **Borderless** or **Windowed** mode. A separate overlay can't draw over exclusive fullscreen.
- The app finds the game and lays a transparent, click-through layer exactly over it. The layer follows the window if it moves or resizes.
- Auto-detect matches any process or window title containing "NBA2K", "NBA 2K" or "2K27", including a minimized game.
- If it still says "not found", pick the game from the **Game window** list (↻ refreshes it). The list shows every open window. Your choice is remembered.
- If the game runs as administrator, Shot Timer shows **Restart as admin**. Without it, Windows can block the HOME key while the game has focus.
- **END** turns the overlay on and off without opening the panel (a small ON / OFF badge shows over the game).
- **HOME** shows and hides the panel. Hiding hands focus back to the game. Drag the panel to move it.

## Settings
- **Release time**: the big number. **−** / **+** step it by 0.005 s. It saves to the current jumper.
- **Jumper**: type a name and **Save** to keep a release time per jump shot.
- **Shoot button**: X (2K default on Xbox), A, B, Y, RB or LB. PlayStation pads work through Steam Input or DS4Windows.
- **Tap filter** (default 120 ms): the meter only appears once the shoot button is held this long, so quick taps like steals or passes don't trigger it. Timing still counts from the moment you pressed.
- **Lag offset**: fires the cue earlier by this many ms to make up for sound or display delay.
- **Sound / Flash**: which cues to use. **Test** plays a demo.
- Meter result colours: green within 15 ms, orange within 40 ms, red beyond.

Settings save to `shot_timer_config.json` next to the exe.

## Run from source
`pip install PySide6` then `python shot_timer.py` (Windows).
