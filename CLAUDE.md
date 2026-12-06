# Owlet Dashboard: repo map

FastAPI + SQLite app (`app/`) with a Tauri Windows shell (`desktop/`). Pages are server-rendered
Python strings of HTML; each page's CSS/JS lives in `app/static/pages/`. Branch `v0.2`. Safety-critical: the low-oxygen alert path (see the
"Not a medical alarm" notes in README) must never be weakened silently.

## Token rules (read first)

- **Never read whole** `app/static/pages/data.js` (137 KB), `now.js` (107 KB), `shell.js` (72 KB).
  Grep for the function/anchor, then `Read` with `offset`/`limit`. `shell.py` (40 KB, mostly HTML)
  likewise; the other page modules are now small.
- **Skip** `docs/` unless the task names it. `docs/*v0.2*` is the v0.2 build plan/handoff (~100 KB;
  current state: `docs/orchestration-v0.2-handoff.md`). `docs/archive/` is finished v0.1 history; never read. `docs/prompts/` holds ready-made task briefs; read only if told.
- **Skip** `*.png`/`*.wav`. `Cargo.lock`, `desktop/{build,dist}`, `.venv`, `data/` and caches are
  blocked from Read in `.claude/settings.json`.
- Use `Grep` for symbols; don't `ls`/`Read` directories to explore.

## Where things live

| Want to change | File (anchor to grep) |
|---|---|
| HTTP routes, API JSON, share links | `app/main.py` (`create_app`; routes are `@app.get/post(...)` inside it; helpers at bottom) |
| Alert JSON for widget/overlay (`/api/widget`, `/api/alert-state`, snooze/ack/test) | `app/main.py` (`_widget_payload`, `alert_state`) + `app/alerts.py` |
| Amber/red alert engine, snooze, timing | `app/alerts.py` (`DeviceAlertTracker`, `AlertMonitor`, `resolve_alert_timing`) |
| Polling Owlet, notifications/events creation | `app/poller.py` (`Poller`); Owlet API adapter only in `app/owlet_client.py` |
| DB schema, migrations, queries | `app/store.py` (`ReadingStore`, `init`, `_ensure_*_schema`) |
| Users, sessions, login and local desktop onboarding | `app/auth_store.py`, `auth_routes.py`, `auth_pages.py`, `security.py`, `ratelimit.py` |
| Data models | `app/models.py`, `notifications.py`, `quality.py` (offline filter) |
| UTC timestamp parsing | `app/timeutil.py` (`parse_time`) |
| Stats / trends / insights | `app/analytics.py`, `oxygen_challenges.py`; client side `app/static/insights.js` |
| Nav bar, tabs, theme, **Settings UI** (incl. "This PC" settings) | js `app/static/pages/shell.js`, "This PC" js `shell-desktop-settings.js`, css `shell-settings.css`; html in `app/shell.py` (`TABS`, `THEME_RESOLVER`, `DESKTOP_SETTINGS_TEMPLATE`, `render_shell`) |
| Today page (`/`) | css `app/static/pages/now.css`, js `app/static/pages/now.js`; html in `app/now_page.py` (`NOW_BODY`) |
| Tonight page (`/night`) | css `app/static/pages/night.css`, js `app/static/pages/night.js`; html in `app/night_page.py` (`NIGHT_BODY`) |
| Page CSS/JS files (`app/static/pages/*.{css,js}`) | served by `page_asset` in `app/main.py` at `/static/pages/<name>` (public, `no-cache`) |
| Rhythms page (`/rhythms`) | css `app/static/pages/rhythms.css`, js `app/static/pages/rhythms.js`; html in `app/rhythms_page.py` (`RHYTHMS_BODY`) |
| Data workbench (`/data`, share pages) | css `app/static/pages/data.css`, js `app/static/pages/data.js`; html + inline `API_BASE`/`SHARE_MODE` config in `app/dashboard.py` (`DATA_BODY`, `render_dashboard`) |
| Always-on-top widget page (`/widget`) | `app/widget_page.py` (`WIDGET_HTML`) |
| Colours / fonts / PWA | `app/static/theme.css`, `static/fonts`, `app/pwa.py` |
| Chart.js + zoom/hammer (pinned, vendored) | `app/static/vendor/` (versions in its `README.md`), served by `vendor_asset` in `app/main.py` |
| Env settings | `app/config.py`, `.env.example` |
| Shared Python/Rust alert-state fixtures | `tests/test_alert_state_fixtures.py` generates and verifies `tests/fixtures/alert_state/payloads.json` |
| Browser behavior tests | `tests/browser.test.cjs`; `tests/harness/browser.cjs` (`loadPage`); `tests/harness/render_page.py` (page templates) |

### Desktop (`desktop/src-tauri/src/`, Rust)

`main.rs` wiring + sidecar spawn · `settings.rs` desktop settings store · `commands.rs` Tauri commands ·
`alert_loop.rs` polls server alert state · `armed.rs` armed verdict + keep-awake · `audio.rs` alarm/chime
(WASAPI) · `overlay.rs` monitor flash · `widget.rs` widget window modes/opacity · `tray.rs`, `tray_icon.rs`
· `hotkeys.rs` · `controller.rs`, `controller_hid.rs` pad snooze · `gamemode.rs` fullscreen detection ·
`autostart.rs` start-with-Windows/first run · `http.rs` local HTTP client.
Python sidecar entry: `desktop/server_entry.py`; build: `desktop/build-sidecar.ps1`; docs: `desktop/README.md`.

### Tests

`tests/test_api.py` (routes; biggest) · `test_alerts.py` · `test_store.py` · `test_analytics.py` ·
`test_auth*.py` · `test_tenancy.py` · `test_settings_page.py` · `test_widget_js.py` runs
`tests/widget_alerts.test.cjs` (node; extracts the `<script>` from `widget_page.py`/overlay)
and `tests/night_narrative.test.cjs` (node; loads `night.js` for `nightStats`/`narrative`).
`tests/browser.test.cjs` boots the shell, Today, Tonight and Rhythms in jsdom with scripted fetch,
per-page local storage and a fake clock. `loadPage` exposes the DOM, request log and `advance(ms)`.
The harness uses the checkout's `.venv` Python when available. Set `PYTHON` to use another interpreter.
Rust tests: `cargo test` in `desktop/src-tauri`.

## Commands

```bash
# if pytest fails with WinError 5 on pytest-of-<user>, add: -p no:cacheprovider --basetemp=.pytest-tmp
.venv/Scripts/python -m pytest -q tests/test_alerts.py   # target one file first
.venv/Scripts/python -m pytest -q                        # full (445 tests)
.venv/Scripts/python -m ruff check app tests desktop scripts
npm ci --include=dev                                    # once per checkout, using the lockfile
node --test tests/*.test.cjs                            # includes browser smoke tests
.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8888
```

## Conventions

- Page HTML is plain Python strings; page CSS/JS is in `app/static/pages/` (served byte-for-byte,
  no build step, not linted). Check by running the page tests. Tests that assert on page text use
  `with_page_assets()` from `tests/conftest.py` (HTML + every linked page file).
- Server values a page script needs go in a small inline config `<script>` in Python, never into
  the static file (see `DATA_BODY`'s `API_BASE`/`SHARE_MODE`). The static files are public.
- Everything is account-scoped (`account_id`/`user_id`); keep tenancy tests passing when touching `store.py`.
- Keep the map current: if you add/move a module or page, update the table above.
