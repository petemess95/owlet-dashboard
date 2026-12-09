# Owlet Dashboard for Windows: user guide

The Windows app shows your baby's Owlet readings on your PC and adds extra low-oxygen
alerts: a screen flash, an alarm sound, and a small always-on-top window with live
readings.

It runs entirely on your PC. There's no separate login: you just connect your Owlet
account the first time. Your Owlet password is saved encrypted on this PC, locked to
your Windows user account, so the app can sign itself back in after the PC has been off.
Nothing is sent anywhere except to Owlet.

> [!CAUTION]
> ### This is not a medical alarm
>
> The alerts are an **extra** layer on your PC. Never rely on them as your only way of
> knowing your baby is in trouble.
>
> - They need **Owlet's servers, your internet and this PC** to all be working. If any
>   of them stops (an Owlet outage, the Wi-Fi drops, the PC sleeps, restarts or crashes,
>   or the app is closed), alerts stop, and the app may not be able to tell you.
> - **Your Owlet base station is still the main alarm.** Keep it plugged in, in the
>   room, and turned up. This app doesn't replace it or the Owlet app.
> - The green **armed** light only means "the alert system on this PC is working". It
>   doesn't mean your baby is fine, and it can't see problems with Owlet or your network.
> - Some full-screen games can cover every window on their screen, and headphones can
>   stop the alarm being heard in the room.

> [!IMPORTANT]
> **Readings are only saved while the app is running.** If you close it, or your PC
> sleeps overnight, those readings are missed for good, because Owlet doesn't keep them
> for later. Missed time shows as a gap in the charts. For round-the-clock history, run
> the [home server version](../README.md#option-2-home-server-with-docker-for-247-history)
> instead.
>
> If you already have a home server collecting from your Owlet account, open it in your
> browser rather than using this app. Two collectors on one Owlet account keep signing
> each other out and leave gaps in both.

## Using the alerts

Everything below is in **Settings** (open the profile menu, then Settings).
**Alerts** settings are saved with your profile. **This PC** settings only appear in the
Windows app and only affect this PC.

### First run: test your alerts

The first time the app starts, Settings opens on **This PC** with a "Test your alerts"
step: fire one amber and one red test, then confirm you saw the flash and heard the
alarm. Until you confirm, every start shows this step again. You can run the tests any
time with the **Test amber** / **Test red** buttons (each runs for 20 seconds; the tray
menu and the widget's right-click menu have them too). **Test red** uses the real alarm
path, so you hear the volume you chose.

### What triggers PC alerts (and what doesn't)

- **Only low oxygen flashes the screen and sounds the alarm.** That means two readings in
  a row below your limits, or Owlet itself reporting low oxygen. Owlet's high or low heart
  rate warnings appear in the bell menu only; they don't flash or sound the alarm.
- **Optional single-reading notification:** the **Low-O₂ alert** under Settings → Alerts &
  reports shows a notification after just one reading below the level you choose. It
  doesn't flash the screen or sound the alarm.
- **If the app's background server restarts**, any alert, snooze or "I'm checking" in
  progress is forgotten until the next fresh readings arrive.

### Settings: Alerts

| Setting | Default | What it does |
| --- | --- | --- |
| Snooze length | 15 s (range 5-120) | How long Snooze silences an amber or red alert before it comes back. The widget button, the overlay hint and the tray menu show your chosen length. With several accounts linked, the shortest one applies. |
| Stale timeout | 60 s (range 30-300) | How old the newest reading can get before the app warns that no data is arriving. |
| Awake chime | Off | A gentle chime, once, when sleep changes from asleep to awake. No flash and nothing to snooze, at most once per 5 minutes, and never during an alert. It plays through this PC's default device. |

### Settings: This PC

| Setting | Default | What it does |
| --- | --- | --- |
| Flash target | Secondary monitor | Where the alert flash appears: the secondary monitor, a border frame round the primary monitor, all monitors, or one specific monitor. With "All monitors" the primary monitor gets a border frame (so you can still see your game) and every other monitor flashes fully. With only one monitor you always get the border frame. |
| Alarm sound | Beep | Beep (the sound earlier versions used), Two-tone, or Pulse. |
| Alarm device | Default device | The default device, **all outputs** (speakers and headset together), or one device from the list. |
| Unmute and raise volume on red | On | A red alert unmutes the alarm device and raises it to the level below, then puts the previous mute and volume back when the alert ends. With it off, the alarm plays at whatever the PC is set to, and a muted PC shows up as an armed problem. |
| Alarm volume level | 60% (range 20-100) | The level a red alert raises the volume to. It only ever raises: if the PC is already louder, it is left alone. |
| Monitoring-loss notice | 5 min | Sends one Windows notification and gentle chime if the dashboard server or Owlet is unreachable, a sock read fails, or Owlet needs you to sign in again. Delayed while an alert is present. |
| Keep this PC awake | On | Stops the PC sleeping on its idle timer while readings are being collected. The screen may still turn off. |
| Start at login | Off | Starts the app with Windows, hidden: you see only the widget, not the dashboard. (First run takes priority: until you confirm the test alerts, the dashboard opens on the test step.) |
| Game mode | Automatic | Automatic: when Windows reports a fullscreen game or app, flash every monitor and shrink the widget to the small pill, then restore both afterwards. Always: do that all the time. Never: use your own flash target and widget size. |
| Hide from screen capture | Off | Keeps the widget and the alert overlay out of OBS and Discord screen shares. They stay visible on your own screen. |

### Snooze and "I'm checking"

| | Snooze | I'm checking (acknowledge) |
| --- | --- | --- |
| Silences | Flash and sound | Flash and sound |
| For how long | Your snooze length (default 15 s), then it comes back if still low | Until oxygen recovers plus 3 minutes, capped at 10 minutes from the press |
| Amber becomes red | Comes back as red when the snooze ends | Breaks through straight away |
| Use it when | You have seen it and need a few seconds | You are on your way to check |

Snooze: click anywhere on a full-screen flash, press the widget's Snooze button, use the
tray menu, or use the snooze hotkey or controller button. **"I'm checking"**: the marked
button at the bottom of the full-screen flash, the tray entry "I'm checking
(acknowledge)", or its hotkey. (A border frame round the primary monitor ignores the
mouse, so use the widget, tray, hotkey or controller there.) While acknowledged, the
widget keeps the alert colour and says "Acknowledged". After the 10-minute cap the alert
returns if oxygen is still low.

Neither is an off switch: if oxygen stays low the alert comes back.

### Hotkeys

Settings, This PC, Hotkeys. All four are **unbound by default**, so they can't clash with
your game's keys. Click a field, then press the keys you want (Esc cancels, Clear removes
the hotkey).

- Actions: **Snooze**, **I'm checking**, **Show/hide widget**, **Toggle click-through**.
- Format: one or more modifiers (Ctrl, Alt, Shift, Win) and then one key, for example
  `Ctrl+Shift+S` or `Alt+F9`. Function keys F1-F24 can stand alone. Two actions can't
  share a combination.
- If another app already holds the combination, the app says so and does not save it.
- Hotkeys are meant to work while a game has focus.

### Controller snooze

Settings, This PC, Controller. Off by default. Choose **Chosen button**, then press the
button (or hold the combination) you want in the capture field.

- It only does anything **while an amber or red alert is showing**. At other times the
  app doesn't read the controller.
- It only **snoozes**. It never uses "I'm checking": that needs the keyboard hotkey, the
  overlay button or the tray.
- **2-second guard:** presses in the first 2 seconds of every appearance of the alert
  are ignored, including each time it returns after a snooze and when amber turns red.
  This keeps a reflex press during play from silencing an alert before you noticed it.
  A button already held when the alert appears doesn't count until you let go and press
  again.
- The game still receives the press; the app can't hide it.
- Works with Xbox controllers (and anything Windows treats as one), and PlayStation
  controllers (DualShock 4, DualSense, DualSense Edge) over USB or Bluetooth, including
  through DS4Windows. Switch controllers need Steam Input or similar.

PlayStation buttons map onto the Xbox names: Cross = A, Circle = B, Square = X,
Triangle = Y, L1/R1 = LB/RB, L3/R3 = stick clicks, Options = Menu, Share/Create = View,
D-pad = D-pad. The PS button and the touchpad click have their own entries. Triggers
(L2/R2) and the sticks themselves can't be chosen.

### The widget and the tray

The widget is a small always-on-top window. Drag it anywhere; it snaps to a monitor's
edge when you let go within 32 pixels of it. Right-click it for the menu: size, opacity,
click-through, test alert, open dashboard, hide.

- **Sizes:** *micro* (a small pill such as `97 · 147`: SpO₂ and pulse), *compact*
  (vitals and status) and *expanded* (adds the last 10 minutes of oxygen with the alert
  thresholds drawn on it, and a sleep timer such as "Asleep 2h 14m" while there is no
  alert or problem to show). The size is remembered.
- **Opacity:** 100, 80, 60 or 40% from the menu.
- **Click-through:** clicks pass through the widget to the window under it. Because you
  can't click it then, turn it off from the tray menu or the click-through hotkey. An
  amber or red alert turns click-through off and makes the widget fully opaque so Snooze
  can be reached; your opacity returns afterwards.
- **Armed dot:** see the next section. It pulses once per new reading, so a frozen feed
  is visible before the stale timeout.
- **Tray icon:** shows the current SpO₂ number in the alert-tier colour. If there is no
  trustworthy reading (stale data, sock off, no account) it shows the normal app icon.
  Left-click opens the dashboard; right-click has the menu (show dashboard, show/hide
  widget, click-through, snooze, I'm checking, test alerts, quit). The tooltip says
  "Not armed" with the first problem when something needs attention.

### What "armed" means, and what to do when it isn't

A green dot (or "Alerts armed on this PC") means **this PC's alert path is working**.
That is all. It is not a statement about your baby and not a guarantee that an alert will
reach you. When something is wrong, the dot turns amber with "!" and the first problem is
shown in words:

| You see | What it means and what to do |
| --- | --- |
| Checking alert status | Just after start-up; it should clear within a few seconds. |
| Alert status unknown | The widget stopped getting answers from the app's alert check. Restart the app. |
| Dashboard server not responding | The built-in server isn't answering. The app restarts it automatically; if this stays, quit and reopen the app. |
| Dashboard server keeps stopping | It restarted 3 times in 10 minutes and the app has stopped trying. Quit and reopen the app. |
| Connecting to Owlet / Waiting for first reading | The collector is starting up or waiting for the first real sock reading. |
| Owlet sign-in needed / Can't reach Owlet, retrying | The collector cannot reach Owlet or needs your Owlet login refreshed. |
| No audio device / Chosen audio device not found / Can't check the audio device | The alarm may have nowhere to play. Plug in or choose a working device in Settings, This PC. |
| Alarm sound fell back to basic playback | The normal alarm path failed, so a basic sound on the default device is used instead. Press Test red to check; restarting the app usually fixes it. |
| Windows is muted | Windows is muted and "Unmute and raise volume on red" is off. Unmute, or turn that setting on. |
| PC may sleep | The app isn't holding the PC awake. Turn "Keep this PC awake" on, or check the Windows power settings. |
| No data for Nm / No recent data / Signal lost | No new reading for longer than the stale timeout, or the sock lost signal. Check the sock, the base station, the Owlet app and your internet. |
| Sock not reporting | An amber warning after a previously reporting sock goes offline for the configured grace period (90 seconds by default). If readings simply stop, the stale timeout comes first. Change either setting under **Settings → Alerts**. Check sock placement, battery, and base station. The repeating chime is quiet in game mode. Acknowledging the warning silences that sock for up to 10 minutes. A new oxygen alert can still sound. |
| Not saving readings | Live alerts still work, but readings can't be saved to your history (for example, the disk is full). |
| Slow polling (up to Nm delay) | Update interval is above 30 seconds, so a two-reading low-oxygen alert can take up to `2 × interval` to fire. Lower **Update every** in Settings → Display for faster alerts. |
| Not monitoring: No Owlet account linked / Sock off / Charging | Shown in grey, not as a fault: this PC isn't the one watching right now, or the sock isn't reporting. Link an account, or check the sock is on and not charging. |

With more than one baby or account, a problem is prefixed with the account name. The
armed check can only notice a problem on Owlet's side or in your network when data goes
stale, which is why the base station remains the primary alarm.

## For developers

Everything from here on is about building the app yourself. You don't need it to use
the app.

The app is a [Tauri](https://v2.tauri.app/) window around the same web dashboard. The
dashboard's server is bundled as `owlet-server.exe` (a frozen FastAPI + SQLite "sidecar")
and listens only on `127.0.0.1:8877`; its data lives in `%LOCALAPPDATA%\owlet-dashboard\`.

### Build prerequisites (one-time)

1. Rust toolchain: `winget install Rustlang.Rustup` then `rustup default stable-msvc`
2. Visual Studio Build Tools with the "Desktop development with C++" workload:
   `winget install Microsoft.VisualStudio.2022.BuildTools`
3. Tauri CLI: `cargo install tauri-cli --version "^2"`
4. Python deps (repo venv): `.venv\Scripts\python -m pip install -e ".[dev]" pyinstaller`

### Build

From the repository root:

```powershell
.\desktop\build-sidecar.ps1                       # freeze the server -> sidecar exe
cd desktop\src-tauri
cargo tauri icon ..\..\app\static\icon-512.png    # generate icons/ (first build only)
cargo tauri build                                  # NSIS installer in target\release\bundle\nsis\
```

Versions: the app, the Python package and the Tauri config are all **0.3.0**
(`pyproject.toml`, `desktop/src-tauri/tauri.conf.json`, `desktop/src-tauri/Cargo.toml`).

`build-sidecar.ps1` works in both Windows PowerShell 5.1 and PowerShell 7. All it does
is freeze the server with PyInstaller, then copy it into `desktop/src-tauri/binaries/`
under the target-triple name Tauri requires.

**Regenerating the web icons.** `scripts/generate_icons.py` redraws the icons in
`app/static` and needs Pillow, which the project `.venv` does not include. Install it
with `.venv/Scripts/python -m pip install Pillow`, or run the script with a Python that
already has it. The installer icons in `desktop/src-tauri/icons/` are separate; make
them with `cargo tauri icon` as in the build steps above.

For iterating without an installer: `cargo tauri dev` (spawns the sidecar and opens
the window; it reuses an already-running server on port 8877 if one exists).

### How it fits together

- `server_entry.py` — sidecar entry point; sets desktop mode (`OWLET_DESKTOP=1`,
  `SEED_DEFAULT_ADMIN=true`, DB in `%LOCALAPPDATA%`) and runs uvicorn on `127.0.0.1:8877`.
  `HOST`, `PORT`, `OWLET_DESKTOP` and `SEED_DEFAULT_ADMIN` are always set, so global
  environment variables cannot override them; only `DATABASE_PATH` can.
- `build-sidecar.ps1` — PyInstaller freeze + copy to `src-tauri/binaries/` with the
  target-triple name Tauri requires.
- `src-tauri/src/main.rs` — spawns the sidecar, waits for the port, opens the window,
  restarts the sidecar if it dies (at most 3 times in 10 minutes), kills it on quit.
- The other modules in `src-tauri/src/`: `alert_loop.rs` (polls the server, drives the
  flash and sound), `armed.rs` (the armed verdict), `audio.rs` (alarm playback, unmute,
  volume), `overlay.rs` (flash windows), `widget.rs` (widget modes, snapping),
  `hotkeys.rs`, `controller.rs` and `controller_hid.rs` (XInput and Sony pads),
  `gamemode.rs`, `autostart.rs`, `tray.rs` and `tray_icon.rs`, and `settings.rs` (the
  shell's own settings file, `%LOCALAPPDATA%\owlet-dashboard\desktop-settings.json`).
- `src-tauri/ui-placeholder/overlay.html` — the flash overlay page.
