# Owlet Dashboard (petemess95 fork)

> Forked from [pbozzay/owlet-dashboard](https://github.com/pbozzay/owlet-dashboard). All
> credit for the original project goes to pbozzay; this fork builds on it with the v0.2
> redesign and Windows desktop alert features below.

An **unofficial**, open-source, self-hosted history collector, analytics dashboard, and
Windows desktop companion for **Owlet Dream Sock / Smart Sock** data. Not affiliated with
or endorsed by Owlet Baby Care.

Owlet Dashboard polls Owlet's unofficial cloud API via
[`pyowletapi`](https://pypi.org/project/pyowletapi/), stores readings locally in SQLite
(SpO₂, heart rate, movement, sleep state, battery, skin temperature), and serves a private
web dashboard with long-term trends far beyond the short window the official Owlet app keeps.
The optional **Windows desktop app** adds an always-on-top vitals widget and an **extra**
low-oxygen alert layer right on your PC (screen flash, alarm sound, hotkeys, and game
controller snooze).

> [!CAUTION]
> ### Not a medical alarm
>
> This is **not a medical device**. Never rely on it as your only way of knowing your baby
> is in trouble.
>
> - It depends on Owlet's cloud, your internet, and this PC/server. If any fail, alerts stop.
> - **The Owlet base station stays the primary alarm.** Keep it plugged in and turned up.
> - The green "armed" indicator only means this PC's alert path is working. It says nothing
>   about your baby.
> - Charts and reports are for looking back at trends, not for medical decisions.

---

## Screenshots

![Today page showing live oxygen, pulse rate, movement, and sleep summary](docs/screenshots/today.png)

| Tonight — Overnight Timeline | Rhythms — Two-Week Sleep Patterns | Data — Raw Vitals Workbench |
|---|---|---|
| ![Tonight page](docs/screenshots/tonight.png) | ![Rhythms page](docs/screenshots/rhythms.png) | ![Data workbench](docs/screenshots/data.png) |
| Minute-by-minute sleep stages paired with 5-minute oxygen lows and dip summaries. | Half-hour sleep heatmap and day-night rhythm trend over two weeks. | Full zoomable raw-data trace, CSV export, daily insights, and O₂ challenge tracking. |

### Desktop Alert Overlays (Ambient Horizon)

| Warning — Low Oxygen (Amber) | Red Alert — Low Oxygen (Red) |
|---|---|
| ![Amber warning overlay](docs/screenshots/alert-amber.png) | ![Red alert overlay](docs/screenshots/alert-red.png) |
| Full-monitor amber horizon flash with 15 s click-to-snooze and "I'm checking" acknowledge. | High-visibility crimson horizon flash paired with the WASAPI alarm (unmutes and raises volume on red). |

*All screenshots use synthetic demo data.*

---

## App Overview

### Web Dashboard & Long-Term History

- **Today:** At-a-glance live SpO₂, pulse rate, movement level, current sleep state, and
  personal asleep baselines — with frozen vitals automatically hidden while the base station
  is off.
- **Tonight:** A full overnight breakdown (7 PM – 7 AM) combining deep/light/awake sleep
  stages with oxygen trends and a list of any oxygen dips below your thresholds.
- **Rhythms:** A two-week, half-hour-by-half-hour sleep heatmap and day-night sleep share
  chart so you can see naps and nighttime sleep consolidate over time.
- **Data Workbench:** Dense raw-data explorer with pan/zoom, smoothing options, sleep-color
  overlays, CSV export, daily insights, and oxygen challenge windows.
- **Night-Sky Theme & PWA:** Modern light and dark themes across Today, Tonight, Rhythms,
  and sign-in pages, installable as a Progressive Web App on phones and tablets.

### Windows Desktop App & PC Alerts (v0.2)

- **Always-on-top Widget & Live Tray:** Draggable, edge-snapping widget in three sizes
  (*micro* pill, *compact*, and *expanded* with a 10-minute SpO₂ sparkline), configurable
  opacity, click-through mode, an "armed" health dot, and a live SpO₂ system tray icon.
- **Layered Low-Oxygen Alerts:** Configurable amber and red alerts with a monitor flash
  (secondary monitor, primary border frame, or all monitors) and a WASAPI alarm (Beep,
  Two-tone, or Pulse) that can unmute and raise volume on red. Flash overlays and the alarm
  are **oxygen-only** (two consecutive low-SpO₂ readings or Owlet oxygen flags; Owlet
  low/high heart-rate flags appear as warning notifications only). The optional **Low-O₂
  notification** (bell/toast) fires on a single reading, and an optional **Monitoring-loss
  notice** (Settings → This PC) can show a one-time toast and gentle chime if readings stop
  or the sock disconnects while no oxygen alert is active (excluding charging). Active alert,
  snooze, and acknowledge state are held in memory and briefly reset on a sidecar restart
  until fresh readings arrive.
- **Snooze & Acknowledge:** Quick **Snooze** (configurable length) or **"I'm checking"**
  acknowledge mode, controllable from the overlay, widget, tray, global hotkeys, or a
  **game controller button** (Xbox / PlayStation, with a 2-second accidental-press guard).
- **Built Around Gaming:** Automatic fullscreen game detection (shrinks widget and flashes
  every monitor), hide-from-screen-capture for OBS/Discord, keep-awake while armed,
  start-with-Windows, and a guided first-run alert test.
- **Manual Updates:** No auto-updater — download new releases from the
  [Releases page](https://github.com/petemess95/owlet-dashboard/releases/latest).

---

## Getting Started

### Option 1: Windows Desktop App

[Download the latest installer](https://github.com/petemess95/owlet-dashboard/releases/latest).
On first launch, choose how you want to run it:

- **Connect to a live server (Recommended if you run Docker):** Uses the desktop app as a
  **view-only** window for your always-on server, giving you uninterrupted 24/7 history
  (view-only — no native PC alerts, widget, or alarm; use **Collect on this PC** for native
  PC alerts).
- **Collect on this PC:** Standalone mode with no server required. Records only while the
  app is open and the PC is awake (sleep leaves permanent gaps), and enables native PC
  alerts, the desktop widget, and the alarm.

> [!IMPORTANT]
> Run **only one collector per Owlet login**, or the collectors will sign each other out and
> leave gaps on both sides. Before relying on PC alerts, press **Test amber** / **Test red**
> in **Settings → This PC**. See [`desktop/README.md`](desktop/README.md) for full alert
> settings, hotkeys, controller mapping, and build instructions.

### Option 2: Run with Docker (Recommended for 24/7 History)

```bash
docker run -d --name owlet-dashboard \
  -p 8888:8888 \
  -v /path/to/appdata/owlet-dashboard:/data \
  ghcr.io/petemess95/owlet-dashboard:latest
```

- **Storage & Permissions:** Data (SQLite) lives in `/data`. The container runs as
  `1000:1000` by default; set `PUID`/`PGID` to match your host share (Unraid: `99`/`100`).
- **Reverse Proxy:** Put an HTTPS reverse proxy in front of port `8888` (see
  [`docs/deployment.md`](docs/deployment.md)). Behind nginx/Caddy in another container, set
  `FORWARDED_ALLOW_IPS` to the proxy's address or Docker network (for example
  `172.16.0.0/12`). Use `*` only if the container's port is not published to the network.
- **Upgrade Note:** Existing setups behind a proxy container must set `FORWARDED_ALLOW_IPS`.
  Without it, the app ignores proxy headers, treats requests as plain HTTP (dropping the
  `Secure` flag on login cookies), and counts all visitors as one IP for login rate limits.
- **First Login & Credentials:** Open the site, create an account, and link your Owlet login
  (region `world` or `europe`). In Docker/server deployments, Owlet passwords are verified
  once and never stored (only OAuth tokens are kept). The Windows desktop app stores the
  Owlet password encrypted with Windows DPAPI (tied to your Windows user account) in
  `%LOCALAPPDATA%\owlet-dashboard\owlet.sqlite3` so it can automatically sign back in if a
  refresh token expires while the PC is off (desktop mode also trusts local processes on
  `127.0.0.1:8877`).
- **Closing Sign-Ups:** Sign-ups are enabled by default. Once your own login exists, set the
  environment variable below to close public sign-ups (creating the first user is always
  allowed):

```dotenv
# ALLOW_SIGNUP=false   # recommended on an internet-facing server once your own login exists
```

---

## Development

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"   # .venv/bin/... on macOS/Linux
.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8888
.venv/Scripts/python -m pytest -q
```

The unofficial Owlet dependency is isolated in `app/owlet_client.py`; if Owlet changes its
API, only that adapter should need updates.

## Built With

[FastAPI](https://fastapi.tiangolo.com/) · [Tauri](https://v2.tauri.app/) ·
[pyowletapi](https://pypi.org/project/pyowletapi/) ·
[aiosqlite](https://github.com/omnilib/aiosqlite) ·
[Pydantic](https://docs.pydantic.dev/) ·
[Chart.js](https://www.chartjs.org/) ·
[argon2-cffi](https://argon2-cffi.readthedocs.io/)

## License

MIT — see [LICENSE](LICENSE). The bundled Source Sans 3 and Source Serif 4 fonts keep
their own SIL Open Font License terms (`app/static/fonts/`).
