# Owlet Dashboard

**Keep your baby's Owlet sock history for as long as you like, and get extra low-oxygen
alerts on your Windows PC.**

The official Owlet app only shows a short window of recent readings. Owlet Dashboard
saves every reading on your own computer or home server, so you can look back over
weeks and months: oxygen levels, heart rate, movement, sleep and battery.

It works with the **Owlet Dream Sock** and **Smart Sock**. It is a free, open-source,
community project. It is **not made by or affiliated with Owlet**.

> [!CAUTION]
> ### This is not a medical alarm
>
> Never rely on this app as your only way of knowing your baby is in trouble.
>
> - It needs Owlet's servers, your internet and your PC (or home server) to all be
>   working. If any of them stops, alerts stop too.
> - The best-effort “Sock not reporting” warning is suppressed during Owlet or
>   internet outages. The Windows app reports those failures separately when it can.
> - **Your Owlet base station is still the main alarm.** Keep it plugged in, in the
>   room, and turned up.
> - The green "armed" light only means the alert system on your PC is working. It says
>   nothing about your baby.
> - The charts are for looking back at patterns, not for making medical decisions.

---

## What it looks like

![The Today page, showing live oxygen, heart rate, movement and sleep](docs/screenshots/today.png)

| Tonight: what happened overnight | Rhythms: two weeks of sleep at a glance |
|---|---|
| ![Tonight page](docs/screenshots/tonight.png) | ![Rhythms page](docs/screenshots/rhythms.png) |
| Sleep stages minute by minute, with oxygen levels and any dips. | When your baby slept each half hour, and how naps and night sleep are settling. |

### Alerts on your PC screen

| Low oxygen warning (amber) | Low oxygen alert (red) |
|---|---|
| ![Amber warning on screen](docs/screenshots/alert-amber.png) | ![Red alert on screen](docs/screenshots/alert-red.png) |
| Your screen glows amber. Click it to snooze, or press "I'm checking". | Your screen glows red and an alarm sounds, even if your PC was muted. |

*All screenshots use made-up example data.*

---

## What you can do with it

### See your baby's history

- **Today:** live oxygen, heart rate, movement and sleep, compared with what's normal
  for your baby.
- **Tonight:** a full overnight summary (7 PM to 7 AM by default) showing deep sleep,
  light sleep, awake time and any oxygen dips.
- **Rhythms:** a two-week picture of when your baby sleeps, so you can watch a routine
  form.
- **Zoom in on a moment:** click a dip, an event or a square on the Rhythms chart to see the readings around it.
- **Download your data** as a spreadsheet file (CSV) from Settings.
- **Light and dark themes**, and you can add it to your phone's home screen like an app.

### Get alerts on your Windows PC (optional)

The Windows app adds a second layer of alerts, which helps if you're at your computer
or gaming with headphones on:

- **A small always-on-top window** with your baby's live oxygen and heart rate. You can
  move it, resize it, make it see-through, and click through it.
- **Screen flash and alarm** when oxygen is low: amber for a warning, red for an alert.
  You choose which screen flashes and which speakers or headset play the alarm.
- **Snooze or "I'm checking"** from the screen, the small window, the taskbar icon, a
  keyboard shortcut, or a button on your Xbox or PlayStation controller.
- **Gaming-friendly:** it notices full-screen games and flashes every screen, and it can
  stay hidden from OBS and Discord screen sharing.
- **Optional heads-up** if readings stop arriving or the sock comes off.

---

## Getting started

There are two ways to use Owlet Dashboard. Pick one.

### Option 1: Windows app (easiest)

Best if you want alerts on your PC and don't run a home server.

1. [Download the latest installer](https://github.com/petemess95/owlet-dashboard/releases/latest)
   (the file ending in `windows-setup.exe`) and run it.
2. Sign in with your Owlet account.
3. Go to **Settings → This PC** and press **Test amber** and **Test red** to check you
   can see and hear the alerts.

Readings are only saved **while the app is open and your PC is awake**. If your PC
sleeps overnight, that night's readings are missed. For round-the-clock history, use
Option 2.

The full guide to alerts, shortcuts and the small window is in
[the Windows app guide](desktop/README.md).

### Option 2: Home server with Docker (for 24/7 history)

Best if you already run a home server (such as Unraid or a NAS). It saves readings all
day and night, and you view it from any browser.

```bash
docker run -d --name owlet-dashboard \
  -p 8888:8888 \
  -v /path/to/appdata/owlet-dashboard:/data \
  ghcr.io/petemess95/owlet-dashboard:latest
```

Then open `http://<your-server>:8888`, create your login, and connect your Owlet
account. The [server setup guide](docs/deployment.md) covers Unraid, file permissions,
HTTPS and backups.

> [!IMPORTANT]
> **Use only one of the two options per Owlet account.** If both the Windows app and a
> server collect from the same Owlet login, they keep signing each other out and you get
> gaps in both. If you already have a server, open it in your browser instead of
> installing the Windows app.

### Updating

There are no automatic updates. Download new versions from the
[Releases page](https://github.com/petemess95/owlet-dashboard/releases/latest), or update
the Docker container.

---

## Your data and privacy

- Everything is saved on **your own PC or server**. Nothing is sent anywhere except to
  Owlet, to fetch the readings.
- **On a server**, your Owlet password is used once to sign in and is never saved.
- **In the Windows app**, your Owlet password is saved encrypted, locked to your Windows
  user account, so the app can sign itself back in after your PC has been off.
- On a server, only the first person can create a login. To let others sign up, set
  `ALLOW_SIGNUP=true`.

---

## For developers and advanced setups

<details>
<summary>Server settings, running from source, and how it works</summary>

### Server settings

- **Data** is stored in an SQLite database in `/data`. The container runs as user
  `1000:1000`; set `PUID`/`PGID` to match your share (Unraid: `99`/`100`).
- **Behind a reverse proxy** (nginx, Caddy and so on), set `FORWARDED_ALLOW_IPS` to the
  proxy's address or Docker network, for example `172.16.0.0/12`. Without it the app
  ignores proxy headers, treats every request as plain HTTP, and counts all visitors as
  one address for login rate limits. Use `*` only if the container's port isn't
  published to your network.
- **Update interval:** sockets are read every 5 seconds by default
  (`POLL_INTERVAL_SECONDS`).
- **Never set `SEED_DEFAULT_ADMIN`** on a server that can be reached from the internet. It
  creates a login with a well-known password. Create your login on the sign-up page
  instead.
- **Owlet region:** choose `world` or `europe` when you connect your Owlet account.
- The Windows app keeps its data in `%LOCALAPPDATA%\owlet-dashboard\` and only accepts
  connections from the PC itself (`127.0.0.1:8877`).

### Running from source

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"   # .venv/bin/... on macOS/Linux
.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8888
.venv/Scripts/python -m pytest -q
```

Building the Windows app is covered in [the Windows app guide](desktop/README.md#for-developers).

### How it works

The server reads from Owlet's unofficial cloud API using
[`pyowletapi`](https://pypi.org/project/pyowletapi/) and stores every reading. All the
Owlet-specific code lives in `app/owlet_client.py`, so if Owlet changes its API only
that file should need updating.

Built with [FastAPI](https://fastapi.tiangolo.com/), [Tauri](https://v2.tauri.app/),
[pyowletapi](https://pypi.org/project/pyowletapi/),
[aiosqlite](https://github.com/omnilib/aiosqlite), [Pydantic](https://docs.pydantic.dev/)
and [argon2-cffi](https://argon2-cffi.readthedocs.io/).

</details>

---

## Credits and licence

This project is a fork of [pbozzay/owlet-dashboard](https://github.com/pbozzay/owlet-dashboard),
and all credit for the original goes to pbozzay. This fork adds the redesigned pages and
the Windows alert app.

Released under the MIT licence (see [LICENSE](LICENSE)). The included Source Sans 3 and
Source Serif 4 fonts keep their own SIL Open Font Licence (`app/static/fonts/`).
