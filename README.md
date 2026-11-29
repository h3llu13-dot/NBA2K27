# Shot Timer Overlay

A practice aid for NBA 2K27 jump-shot timing. You type a release time (say 0.41). When you press shoot, the app counts and gives you a click and a green flash at that moment, so you know when to let go. After each shot it shows when you actually released and how many ms early or late you were.

It only **reads** your controller. It never presses or releases anything for you.

## What I assumed
- Windows PC with the game in **Borderless** or **Windowed** mode (exclusive fullscreen hides overlays).
- Xbox-style (XInput) controller. A PlayStation pad works through Steam Input or DS4Windows.
- Shooting with the **X button** (2K's default on Xbox). You can pick A, B, Y, LB or RB instead. Stick shooting isn't supported yet.

## Run it (exe, no Python needed)
Download **ShotTimer.exe** from the [latest release](https://github.com/h3llu13-dot/NBA2K27/releases/tag/latest) and double-click it. Windows SmartScreen may warn because the exe isn't signed: click "More info" then "Run anyway". Every push to `main` rebuilds it.

## Run it from source
1. Install Python 3.9 or newer from python.org (tick "Add Python to PATH").
2. Put `shot_timer.py` in a folder and double-click it, or run `python shot_timer.py`.
3. Check the panel says "Controller: connected".

## In game
- The app finds the game window by its title ("NBA 2K27") and pins itself to it. The green cue bar sits centred on the game, a little below the middle, and follows the window if you move or resize it. Clicks pass through the bar.
- **HOME** shows and hides the settings panel. Hiding it hands focus back to the game. The panel opens at the top-left of the game, and you can drag it by any empty spot.
- The panel's bottom line says "Game window: attached" when it has found the game. If it can't find it, the cue falls back to the centre of your screen.
- Use **Quit** on the panel to close the app.

## Use it
- **Release time (s)**: your target, for example `0.41`. Press Enter to apply, or use **-** and **+** to step it by 0.005 s. Changes save to the current jumper profile.
- **Jumper profile**: type a name (like "Base 98"), set its time, click **Save profile**.
- **Lag offset (ms)**: fires the cue earlier by this much to make up for sound or display delay. Start at 0. If you're always late when releasing on the click, raise it by 10 to 20.
- **Test cue**: plays the click and flash so you can see where the bar sits.
- **Last release**: green within 15 ms, orange within 40 ms, red beyond that.

Settings save to `shot_timer_config.json` next to the script.
