# Task: fix the edge cases found in the November 2026 repo review

Repo: `P:\codex\owlet-dashboard fork`. Read `CLAUDE.md` first (repo map + token rules). Do **not**
read `docs/` beyond this file.

This plan has 12 tasks (T1–T12). Each one says which files it touches, the exact change, the tests
to add, and when it is done. Do them **in the order listed** unless the table says a task is
independent. Commit after each task.

---

## 0. Ground rules (apply to every task)

1. **Branch.** Start from a clean tree (`git status`; only `.claude/launch.json` and this plan
   file, `docs/prompts/review-fixes.md`, may be untracked). Create `review-fixes` off `v0.2`
   (check it out first if you're elsewhere; `extract-page-assets` is one commit behind and is the
   wrong base). Never push.
2. **Safety-critical code.** `app/alerts.py`, `app/poller.py` and the `/api/alert-*` routes feed
   the low-oxygen alarm. Rules:
   - Never change `app/alerts.py` in this plan. No task needs it.
   - In the poll loop, a reading must reach `self._feed_alerts(reading)` **before** the database
     write. That order is tested (`test_alerts_survive_a_failing_database_write`). Keep it.
   - Do not edit or delete any existing assertion in `tests/test_alerts.py`. Only add tests. If an
     existing alert test fails, the change is wrong: fix the code, not the test.
3. **Running tests on this machine.** The default pytest temp folder is access-denied here, so
   always pass a basetemp:
   ```bash
   .venv/Scripts/python -m pytest -q -p no:cacheprovider --basetemp=.pytest-tmp tests/test_alerts.py
   ```
   Run the one file you touched first, then the full suite (`... --basetemp=.pytest-tmp` with no
   path). Baseline is **266 passed**. The suite must stay green after every task.
   Also: `node --test tests/widget_alerts.test.cjs` (71 pass) and, for T2 only,
   `cargo test` in `desktop/src-tauri`.
4. **Token rules.** Never read `app/static/pages/{data,now,shell}.js` whole. Grep for the anchor
   and read with `offset`/`limit`. `.venv` is blocked from reading. Don't try to get around that.
5. **Commits.** One commit per task, plain-sentence subject in the repo's style (for example
   `Keep retrying the Owlet connection after a failed start`). End the message with the usual
   `Co-Authored-By` trailer. Don't amend.
6. **Report.** After each task, report: files changed, tests added, the test-run summary line,
   and anything you couldn't verify.

### Task order, complexity and suggested worker

Complexity is 1 (mechanical) to 5 (hard, safety-critical, cross-cutting). Worker names are the
agent types in this repo's setup: `worker-mechanical` (Haiku, medium effort), `worker-rocket`
(Haiku, extra effort), `worker-standard` (Opus, low effort), `worker-complex` (Opus, medium effort).

| # | Task | Complexity | Worker | Files | Depends on |
|---|---|---|---|---|---|
| T1 | Collector keeps retrying; sign-in problems surfaced | 5 | worker-complex | `app/owlet_client.py`, `app/poller.py`, `app/main.py`, tests | – |
| T2 | Desktop "armed" fault for collector problems | 3 | worker-standard | `desktop/src-tauri/src/armed.rs` (+ wherever problem codes are rendered) | T1 |
| T3 | Poll every sock on the account | 5 | worker-complex | `app/owlet_client.py`, `app/poller.py`, `app/main.py`, tests | T1 |
| T4 | Re-link keeps settings; pollers stopped and closed cleanly | 3 | worker-standard | `app/main.py`, `app/store.py`, `app/poller.py`, tests | T3 |
| T5 | Custom low-O2 notification can't miss a second dip | 3 | worker-standard | `app/poller.py`, tests | T3 |
| T6 | Warn that slow polling delays alerts | 2 | worker-rocket | `app/shell.py`, `app/static/pages/shell.js`, `shell-settings.css`, tests | independent |
| T7 | Share links scoped to one user; health hides DB path | 4 | worker-complex | `app/main.py`, `app/auth_store.py`, `app/store.py`, `app/config.py`, `.env.example`, tests | T4 |
| T8 | Desktop mode rejects foreign Host headers | 3 | worker-standard | `app/main.py`, `tests/conftest.py`, tests | T7 |
| T9 | Bad input returns 400, not 500 | 3 | worker-standard | `app/main.py`, tests | T8 |
| T10 | Docker trusts forwarded IPs only from the proxy | 1 | worker-mechanical | `Dockerfile`, `README.md` | independent |
| T11 | Optional switch to turn sign-ups off | 2 | worker-rocket | `app/config.py`, `app/auth_routes.py`, `app/auth_pages.py`, `.env.example`, `README.md`, tests | T7 (uses `list_user_ids`) |
| T12 | Lint clean + test-temp note | 1 | worker-mechanical | `pyproject.toml`, all ruff-fixed files, `CLAUDE.md`, `.gitignore` | **last** |

`app/main.py` is touched by T1, T3, T4, T7, T8 and T9, so those must run one after another. T6 and
T10 touch files nothing else touches and can run at any time.

---

## T1. The collector keeps retrying, and sign-in problems are surfaced

### Problem
`create_account_poller` (`app/poller.py`) calls `client.connect()` before a `Poller` exists. If
that fails (PC booted before Wi-Fi, Owlet outage, DNS), `lifespan` in `app/main.py` (around lines
181–195) logs, marks the account `needs_reauth`, and **no poller is ever started**. On the next
boot the filter at `main.py` ~line 176 (`refresh_token and status == "active"`) skips the account,
so on a server collection never resumes. Nothing in the UI reads `needs_reauth`. I reproduced this.

A related problem: when the Owlet login dies **mid-run**, `Poller._run` logs "will retry" forever
and the account status stays `active`, so the user is never told to sign in again.

### Design
- The poller connects **lazily inside its own loop** and retries with capped backoff, so a failed
  start just means "retrying", not "dead".
- Login failures are recognised by class name (pyowletapi's auth exceptions). pyowletapi may also
  raise its auth error for rate limiting or a server error, so one failure proves nothing: only
  after **three login failures in a row** is
  the account marked `needs_reauth` once, one critical notification is written (it appears in
  the existing bell, toast and system-notification path with no new UI), and retries slow down.
- The first successful read clears everything. `_persist_tokens` already writes `status="active"`.
- `/api/alert-state` gains `collector_status`, and `collecting` becomes per-user.

### Steps

**1. `app/owlet_client.py`: auth-error helper.** Add near the top, after `logger`:

```python
# pyowletapi's sign-in failures, matched by class name so a renamed or missing
# exception class can never break this import.
AUTH_ERROR_NAMES = frozenset({
    "OwletAuthenticationError",
    "OwletEmailError",
    "OwletPasswordError",
    "OwletCredentialsError",
})


def is_auth_error(exc: BaseException) -> bool:
    """True when exc (or anything in its cause/context chain) is an Owlet sign-in failure."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in AUTH_ERROR_NAMES:
            return True
        current = current.__cause__ or current.__context__
    return False
```

Then try to confirm the names:
`.venv/Scripts/python -c "import pyowletapi.exceptions as e; print(sorted(n for n in dir(e) if n.startswith('Owlet')))"`.
(At review time it printed `OwletAuthenticationError`, `OwletConnectionError`,
`OwletCredentialsError`, `OwletDevicesError`, `OwletError`; the Email/Password names are from other
pyowletapi versions and are harmless to keep.)
If that command is denied, keep the four names above and say so in your report. If it runs and a
sign-in-related class has a different name, add it to the set. Don't add `OwletConnectionError`
or `OwletDevicesError`: those are not sign-in failures.

**2. `app/poller.py`: Poller state and status.** Add module constants under `logger`:

```python
CONNECT_RETRY_MAX_SECONDS = 60    # network-type failures: come back fast
SIGNIN_RETRY_MAX_SECONDS = 1800   # Owlet rejected the login: don't hammer it (lockout risk)
RETRYING_AFTER_FAILURES = 3       # one blip shouldn't flip the status
SIGNIN_AFTER_FAILURES = 3         # login failures in a row before "sign-in needed"
```

Add `ConnectOnce = Callable[[], Awaitable[None]]` next to `ReadOnce`, and import `is_auth_error`
from `app.owlet_client`.

`Poller.__init__` gets a new keyword `connect: ConnectOnce | None = None` (keep every existing
parameter and default; tests build `Poller(store, read_once=None, account_id=...)`). Store it, and add:

```python
self.connect = connect
self._connected = connect is None
self.consecutive_failures = 0
self.has_succeeded = False
self.needs_signin = False
self._auth_failures = 0
self._signin_reported = False
self.client = None  # set by whoever creates the poller (T4 uses it); may stay None
```

Add:

```python
@property
def status(self) -> str:
    """"ok" | "starting" | "retrying" | "needs_signin" for /api/alert-state."""
    if self.needs_signin:
        return "needs_signin"
    if self.consecutive_failures >= RETRYING_AFTER_FAILURES:
        return "retrying"
    if not self.has_succeeded:
        return "starting"
    return "ok"

def _retry_delay(self) -> float:
    base = max(self.interval_seconds, 5)
    cap = SIGNIN_RETRY_MAX_SECONDS if self.needs_signin else CONNECT_RETRY_MAX_SECONDS
    return min(cap, base * 2 ** min(max(self.consecutive_failures - 1, 0), 6))
```

**3. Rewrite `Poller._run`** so it looks like this (keep the readiness block exactly as it is now):

```python
async def _run(self) -> None:
    while not self._stop.is_set():
        delay: float = self.interval_seconds
        try:
            if not self._connected:
                await self.connect()  # type: ignore[misc]
                self._connected = True
            await self._poll_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._on_failure(exc)
            if not self._connected or self.needs_signin:
                delay = self._retry_delay()
        try:
            await self._maybe_send_readiness()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Readiness report failed; will retry")
        await asyncio.sleep(delay)
```

Note that a failed **read** while connected keeps the normal interval (a blip mustn't slow alert
recovery). Only connect failures and sign-in failures back off.

```python
async def _poll_once(self) -> None:
    result = await self.read_once()
    readings = result if isinstance(result, list) else [result]
    for reading in readings:
        try:
            await self._process_reading(reading)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not process reading serial=%s", reading.device_serial)
    await self._on_success()

async def _process_reading(self, reading: OwletReading) -> None:
    reading = self._frozen.mark(reading)
    # Alerts first: a failing database write (disk full, locked
    # file) must never keep a low reading from the alert engine.
    await self._feed_alerts(reading)
    await self.store.insert_reading(reading, account_id=self.account_id)
    await self._check_custom_alert(reading)
    logger.info(
        "stored owlet reading serial=%s hr=%s spo2=%s",
        reading.device_serial, reading.heart_rate, reading.oxygen_saturation,
    )

async def _on_success(self) -> None:
    self.consecutive_failures = 0
    self.has_succeeded = True
    self.needs_signin = False
    self._auth_failures = 0
    self._signin_reported = False
    try:
        await self._persist_tokens()  # also writes status="active"
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Could not save Owlet tokens for account_id=%s", self.account_id)

async def _on_failure(self, exc: Exception) -> None:
    self.consecutive_failures += 1
    if is_auth_error(exc):
        self._auth_failures += 1
        logger.warning(
            "Owlet rejected the sign-in for account_id=%s (%d in a row)",
            self.account_id, self._auth_failures,
        )
        if self._auth_failures >= SIGNIN_AFTER_FAILURES:
            self.needs_signin = True
            await self._report_signin_needed()
    else:
        self._auth_failures = 0
        logger.error("Owlet poll failed; will retry", exc_info=exc)

async def _report_signin_needed(self) -> None:
    if self._signin_reported or self.account_id is None:
        return
    self._signin_reported = True
    try:
        await self.store.update_account_status(self.account_id, "needs_reauth")
        await self.store.insert_custom_notification(
            account_id=self.account_id,
            device_serial="owlet-account",
            recorded_at=datetime.now(timezone.utc),
            event_type="owlet_signin_needed",
            severity="critical",
            title="Owlet sign-in needed",
            message=(
                "The dashboard can't sign in to Owlet. Readings and alerts are paused "
                "until you link this account again in Settings."
            ),
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Could not record the sign-in problem for account_id=%s", self.account_id)
```

Behaviour change to check: DB-write failures used to count as "poll failed". Now they're logged
per reading and do **not** count as collector failures. That's intended. The existing test
`test_alerts_survive_a_failing_database_write` must still pass unchanged.

**4. `create_account_poller` no longer touches the network.** Replace its body:

```python
client = OwletClient(...same arguments as now...)
account_id = int(account["id"])

async def connect() -> None:
    await client.connect()
    client.discard_password()
    await store.update_account_tokens(
        account_id,
        api_token=client.tokens.get("api_token"),
        api_token_expiry=client.tokens.get("expiry"),
        refresh_token=client.tokens.get("refresh"),
        status="active",
    )

poller = Poller(
    store=store,
    read_once=client.read_once,   # T3 changes this to client.read_all
    interval_seconds=interval_seconds,
    account_id=account_id,
    token_snapshot=lambda: client.tokens,
    connect=connect,
)
poller.client = client
return poller, client
```

Keep it `async def` so callers don't change. `create_owlet_poller` needs no change.

**5. `app/main.py` lifespan.**
- Change the account filter to include accounts that were wrongly flagged earlier:
  ```python
  token_accounts = [
      account
      for account in accounts
      if account.get("status") != "disconnected"
      and (account.get("refresh_token") or account.get("owlet_password"))
  ]
  ```
- In the `except Exception:` around `create_account_poller`, delete the
  `await store.update_account_status(int(account["id"]), "needs_reauth")` line. Keep the
  `logger.exception`. Creation no longer does network I/O, so an exception there is a bug, not a
  sign-in problem.

**6. `/api/alert-state` reports the collector per user.** Inside `create_app`, add a helper:

```python
def _collector_summary(ids: list[int]) -> tuple[bool, str]:
    """(collecting, collector_status) for the caller's own accounts only."""
    wanted = set(ids)
    mine = [p for p in state.get("pollers", []) if getattr(p, "account_id", None) in wanted]
    if not mine:
        return False, "none"
    statuses = {getattr(p, "status", "ok") for p in mine}  # test fakes have no status
    for worst in ("needs_signin", "retrying", "starting"):
        if worst in statuses:
            return True, worst
    return True, "ok"
```

In `alert_state`, `widget_series` and `alert_test`, replace `bool(state.get("pollers"))` with
`collecting` from `_collector_summary(ids)`. In `alert_state` and `alert_test`, add
`payload["collector_status"] = status` to the dict `ALERTS.state(...)` returns before returning
it. Leave `/api/health`'s `collecting` as it is.

### Tests to add (`tests/test_api.py`, or a new `tests/test_collector.py`)
Build a fake store: a class with async `insert_reading`, `get_account` (returning
`{"dashboard_preferences": {}, "display_name": "x"}`), `update_account_status`,
`insert_custom_notification`, `update_account_tokens`, `get_analysis_readings` and
`get_care_events` that record their calls. Or use a real `ReadingStore(tmp_path/...)`. Always set
`poller._retry_delay = lambda: 0` and `interval_seconds=0`, and stop the loop from inside
`read_once` with `poller._stop.set()` (the pattern in `tests/test_alerts.py` ~line 615).
Call `ALERTS.reset()` before and after.

1. `test_poller_retries_connect_until_it_succeeds`: `connect` raises `OSError` twice, then
   succeeds; `read_once` returns one reading and sets stop. Assert connect was called 3 times,
   one reading was stored, `poller.status == "ok"`, `update_account_status` never called.
2. `test_poller_marks_needs_reauth_once_on_signin_failure`: define
   `class OwletAuthenticationError(Exception): pass` in the test. `connect` raises it 5 times, then
   the test stops the loop. Assert status is `"needs_signin"`, `update_account_status` called
   exactly once with `"needs_reauth"`, exactly one notification with
   `event_type == "owlet_signin_needed"`.
   Also `test_one_signin_failure_is_not_reported`: connect raises the auth error once, then
   succeeds; one read. Assert `update_account_status` and `insert_custom_notification` were never
   called and status is `"ok"`.
3. `test_signin_failure_clears_after_a_successful_read`: connect fails 3 times with the auth error,
   then succeeds; one read. Assert `poller.needs_signin is False` and `update_account_tokens`
   was called with `status="active"` (needs a `token_snapshot`).
4. `test_is_auth_error_follows_the_cause_chain`: `RuntimeError` raised `from` an
   `OwletPasswordError` instance → True. Plain `OSError` → False.
5. `test_boot_starts_a_poller_for_needs_reauth_account` (async, real store): create a user and an
   account with `refresh_token="r"`, `status="needs_reauth"`, `user_id=user["id"]`. Monkeypatch
   `app.poller.OwletClient` with a fake whose `connect`/`read_once` await
   `asyncio.sleep(3600)` and whose `tokens` is `{}`, plus `discard_password`/`close`. Use
   `create_app(..., start_poller=True)` and a `client_for(app, session)` context. Assert
   `app.state.owlet_state["pollers"]` has one poller for that account, and
   `GET /api/alert-state` → `collecting is True`, `collector_status == "starting"`.
6. `test_alert_state_collecting_is_per_user`: two users; append
   `SimpleNamespace(account_id=<user A's account>, interval_seconds=5, status="ok", client=None,
   stop=<an async no-op>)` (T4's shutdown calls `stop()` on every poller) to
   `app.state.owlet_state.setdefault("pollers", [])`. User A: `collecting True`,
   `collector_status "ok"`. User B: `collecting False`, `"none"`.

### Done when
All six tests pass, the full suite is still green, and `git diff app/alerts.py` is empty.

---

## T2. Desktop "armed" panel names the collector problem

### Problem
`desktop/src-tauri/src/armed.rs::server_checks` only knows `collecting == false` ("No Owlet account
linked"). After T1, a signed-out or unreachable collector shows as `collecting: true`, so the
desktop would say "armed" while nothing arrives.

`not_collecting` is the wrong code for this: `armed.rs` treats it as informational (the "first
fault" helper near line 131 skips it). When the collector never connected there are no devices, so
no `stale` fault appears either. A dead collector must be a real fault.

### Steps
1. Add a new fault code `"collector"` to `ORDER`, right after `"server"` (the array becomes
   `[&str; 8]`).
2. In `server_checks`, right after the existing
   `if state["collecting"].as_bool() == Some(false) { … }` block, add:

   ```rust
   match state["collector_status"].as_str() {
       Some("needs_signin") => problems.push(problem("collector", "Owlet sign-in needed")),
       Some("retrying") => problems.push(problem("collector", "Can't reach Owlet, retrying")),
       _ => {}
   }
   ```

   A missing field (older server, remote mode, `unreachable_state`) falls through to `_`. That's
   intended.
3. Grep for where problem codes are consumed (`"stale"` and `not_collecting` in
   `desktop/src-tauri/src/*.rs`, `app/static/pages/shell-desktop-settings.js`,
   `app/widget_page.py`). If any place switches on the code (icon, colour, text), make
   `"collector"` behave like `"stale"` there. If nothing switches on it, change nothing and say so.

### Tests
In the `#[cfg(test)]` module of `armed.rs`, copy the pattern of an existing `verdict` test (grep
`fn verdict` and the tests below it) and add:
- a state with `"collecting": true, "collector_status": "needs_signin"` → `armed` false, a problem
  with code `"collector"` and text `"Owlet sign-in needed"`, and the first-fault helper returns it.
- the same with `"retrying"` → `"Can't reach Owlet, retrying"`.
- `"ok"` → no `collector` problem.

Run `cargo test` in `desktop/src-tauri`. It can take minutes, so run it in the background.

### Done when
`cargo test` passes. Report every file touched in step 3.

---

## T3. Poll every sock on the account

### Problem
`OwletClient.connect` (`app/owlet_client.py` lines 56–66) picks **one** device. A family with twins
or two socks gets no monitoring on the second sock, and nothing says so. Everything downstream
already handles several serials: alert trackers are keyed `(account_id, serial)`, `readings` rows
carry `device_serial`, and `/api/devices` lists them.

Two risks this task must handle, not just report:
- **A retired or idle extra sock.** It keeps returning the same old timestamp. Its alert tracker
  would go stale after 60 s and stay stale (`is_stale` in `app/alerts.py`), and the desktop treats
  stale as a fault, so that family would never see "armed" again. Step 2 gates this.
- **Pages that assume one sock.** If a page shows "the latest reading" across all serials, two
  socks would make the vitals flip between babies. Step 0 checks this first.

### Steps

**0. Check the pages before writing code (stop if they fail).** Without reading the big JS files
whole, find how each of these picks its device when an account has two serials: the Today page
(`app/static/pages/now.js`; grep `api/devices`, `device=`), the widget (`_widget_payload` in
`app/main.py`, `app/widget_page.py`), and `latest_reading_device` in `app/store.py`. For each, say
whether it (a) filters by one chosen serial, (b) shows every device, or (c) mixes readings from
all serials. If any is (c), **stop T3 here**, report what you found, and go on to T4 (T4 and T5
don't need T3's code; skip T5's per-sock test). Don't build UI in this task.

**1. `app/owlet_client.py`.**
- Add a module function:
  ```python
  def _is_sock(candidate: dict[str, Any]) -> bool:
      device = candidate.get("device", candidate)
      model = str(device.get("oem_model") or device.get("model") or "").lower()
      return "ss3" in model or "sock" in model
  ```
- In `__init__`, replace `self.sock: Sock | None = None` with `self.socks: list[Sock] = []`.
- Add a read-only property so nothing else breaks:
  ```python
  @property
  def sock(self) -> Sock | None:
      return self.socks[0] if self.socks else None
  ```
- `connect()`: after `devices = _unwrap_devices(...)` and the empty check:
  ```python
  chosen = [d for d in devices if _is_sock(d)] or [devices[0]]
  self.socks = [Sock(self.api, d.get("device", d)) for d in chosen]
  logger.info(
      "Connected to %d Owlet device(s): %s",
      len(self.socks), ", ".join(str(s.serial) for s in self.socks),
  )
  ```
- Split reading into one-sock and all-socks. Read the socks **one after another, not with
  `gather`**: they share one aiohttp session and token refresh.
  ```python
  async def _read_sock(self, sock: Sock) -> OwletReading:
      response: dict[str, Any] = await sock.update_properties()
      properties = response.get("properties") or {}
      raw_properties = response.get("raw_properties") or {}
      return normalize_reading({**raw_properties, **properties}, device_serial=sock.serial)

  async def read_all(self) -> list[OwletReading]:
      """One reading per sock. A sock that fails is logged and skipped; only
      when every sock fails does this raise (the first error), so sign-in
      errors still reach the poller."""
      if not self.socks:
          await self.connect()
      readings: list[OwletReading] = []
      errors: list[Exception] = []
      for sock in self.socks:
          try:
              readings.append(await self._read_sock(sock))
          except Exception as exc:  # CancelledError is BaseException, so it propagates
              errors.append(exc)
              logger.warning("Owlet read failed for device serial=%s: %s", sock.serial, exc)
      if not readings:
          raise errors[0]
      return readings

  async def read_once(self) -> OwletReading:
      return (await self.read_all())[0]
  ```
- Grep `app/` and `desktop/server_entry.py` for `.sock` to confirm nothing assigns `client.sock`.

**2. `app/poller.py`.**
- `self._frozen` becomes a per-serial dict: `self._frozen: dict[str, FrozenVitalsDetector] = {}`.
  In `_process_reading`:
  ```python
  detector = self._frozen.setdefault(reading.device_serial, FrozenVitalsDetector())
  reading = detector.mark(reading)
  ```
  Grep `tests/` for `_frozen` first: today only `FrozenVitalsDetector` is used directly, so no test
  breaks.
- **Gate for an idle extra sock.** Only on accounts with more than one sock, a serial is fed to the
  alert engine from its first *fresh* reading onward. Single-sock accounts behave exactly as now.
  This is the one allowed exception to "alerts before the database write" in rule 0.2, and it
  never applies to a sock that has been live in this run. Add `FRESH_READING_SECONDS = 600`, and in
  `__init__`: `self._multi_sock = False` and `self._live_serials: set[str] = set()`. In
  `_poll_once`, before the loop: `self._multi_sock = self._multi_sock or len(readings) > 1`. Add:
  ```python
  def _alerts_ready(self, reading: OwletReading) -> bool:
      """False only for an extra sock that hasn't reported fresh data in this run."""
      if not self._multi_sock or reading.device_serial in self._live_serials:
          return True
      age = (datetime.now(timezone.utc) - reading.recorded_at).total_seconds()
      if is_offline_reading(reading) or age > FRESH_READING_SECONDS:
          return False
      self._live_serials.add(reading.device_serial)
      logger.info("Sock serial=%s is live; alerts now watch it", reading.device_serial)
      return True
  ```
  and in `_process_reading` change the alert line to
  `if self._alerts_ready(reading): await self._feed_alerts(reading)`. Check that
  `reading.recorded_at` is timezone-aware (see `normalize_reading` in `app/models.py`); if it can
  be naive, treat naive as UTC. The existing `test_alerts_survive_a_failing_database_write` is
  single-sock and must pass unchanged.
- In `create_account_poller`, use `read_once=client.read_all`. `_poll_once` from T1 already
  accepts a list.

**3. `app/main.py` `_link_owlet_account`.** The `Poller(...)` it builds uses
`read_once=client_for_poller.read_once`. Change that to `.read_all`. Also set
`poller.client = client_for_poller` (T4 relies on it).

The test fakes `FakeOwletClient` in `tests/test_api.py` (~lines 1105 and 1151) have no `read_all`.
They only run with `start_poller=False`, so the poller is never built. Leave them alone.

### Tests (`tests/test_owlet_client.py`, new)
Monkeypatch `app.owlet_client.OwletAPI` with a fake class: its `__init__(*a, **k)` accepts
anything, it has async `authenticate()` and async `get_devices()` returning a list you control,
`tokens = {}`, and async `close()`. Monkeypatch `app.owlet_client.Sock` with a fake
`Sock(api, device)` whose `serial = device["dsn"]` and whose async `update_properties()` returns
`{"properties": {"heart_rate": 120, "oxygen_saturation": 97, "last_updated": "2026-11-14T01:00:00Z"}}`,
or raises when the test wants it to.

1. Two devices with `oem_model` `"SS3"` plus one `"OCAM"` camera → `client.socks` has the two
   socks; `read_all()` returns two readings with those serials.
2. No device matches → falls back to the first device only.
3. One sock's `update_properties` raises `OSError` → `read_all()` returns the other reading.
4. Every sock raises → `read_all()` raises the first error.
5. Poller test: `read_once` returns a list of two readings (serials `A1`, `B2`) and stops the loop.
   Give both readings a `last_updated` of now. Assert two `insert_reading` calls and two trackers
   in `ALERTS.trackers`. `ALERTS.reset()` before and after.
6. `test_idle_extra_sock_is_stored_but_not_alerted`: same, but `B2`'s `last_updated` is two days
   old. Assert two `insert_reading` calls and exactly one tracker (`A1`). Then a second poll where
   `B2` is fresh → two trackers.
7. `test_single_sock_old_reading_still_reaches_alerts`: one reading with a two-day-old
   `last_updated` → one tracker (the gate is off for single-sock accounts).

### Done when
Step 0's findings are in the report, new tests pass, the full suite is green, and `client.sock`
still works (property).

Also report as follow-ups (don't build): a sock that fails every read is only logged (collector
status stays "ok"), and whether the Today page lets the user choose between two socks.

---

## T4. Re-linking keeps the account's settings; pollers stop and close cleanly

### Problems (all in `app/main.py`)
1. `_link_owlet_account` (~line 573) builds the new poller with `settings.poll_interval_seconds`,
   ignoring the account's saved `poll_interval_seconds`. The UI shows 10 s while it polls at the
   default until restart.
2. Re-linking an existing account (the `if existing is not None:` branch, ~line 540) only updates
   tokens. On desktop, `disconnect_account` set `owlet_password = NULL`, and re-linking never
   saves it again, so the "dead refresh token" backup is gone. A changed **region** isn't saved
   either.
3. Pollers created by linking (when none existed at boot) live in a list `lifespan` never stops,
   and unlink/disconnect/relink stop the poller but never `close()` its `OwletClient`.

### Steps

**1. `app/store.py`:** add next to `update_account_tokens`:
```python
async def update_account_login(
    self, account_id: int, *, region: str, owlet_password: str | None
) -> None:
    """Re-link: save the region and (desktop only) the Owlet password again."""
    await self.init()
    async with self._connect() as db:
        await db.execute(
            "UPDATE accounts SET region = ?, owlet_password = ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (region or "world", owlet_password, account_id),
        )
        await db.commit()
```

**2. `_link_owlet_account`, existing-account branch:** after `update_account_tokens(...)` and
before `account = await store.get_account(account_id)`, add:
```python
await store.update_account_login(
    account_id,
    region=region,
    owlet_password=password if settings.desktop_mode else None,
)
```

**3. Poll interval:** in the `Poller(...)` built by `_link_owlet_account`:
```python
interval_seconds=int(account.get("poll_interval_seconds") or settings.poll_interval_seconds),
```
(`account` is already the fresh row at that point.)

**4. One helper to stop an account's pollers.** Inside `create_app`, add:
```python
async def _stop_account_pollers(account_id: int) -> None:
    live = state.setdefault("pollers", [])  # type: ignore[union-attr]
    clients = state.setdefault("clients", [])  # type: ignore[union-attr]
    for poller in [p for p in live if getattr(p, "account_id", None) == account_id]:
        await poller.stop()
        live.remove(poller)
        client = getattr(poller, "client", None)
        if client is not None:
            if client in clients:
                clients.remove(client)
            try:
                await client.close()
            except Exception:
                logger.exception("Could not close the Owlet client for account_id=%s", account_id)
```
Use it in three places, replacing their inline `for … in [p for p in live …]: stop/remove` loops:
`_link_owlet_account` (the "exactly one poller per account" block), `unlink_account`,
`disconnect_account`. Keep each route's other behaviour.

**5. Shutdown stops everything, wherever it was created.** In `lifespan`'s `finally:`, replace the
two loops over the local `pollers`/`clients` lists with:
```python
for poller in list(state.get("pollers", [])):  # type: ignore[union-attr]
    await poller.stop()
for client in list(state.get("clients", [])):  # type: ignore[union-attr]
    try:
        await client.close()
    except Exception:
        logger.exception("Could not close an Owlet client at shutdown")
```
In the boot loop, also set `poller.client = client` (`create_account_poller` already does it
after T1; harmless to keep).

This shutdown loop breaks one existing test: `test_poll_interval_preference_updates_account_and_live_poller`
(`tests/test_api.py` ~line 991) puts a `SimpleNamespace` poller with no `stop` into the state and
runs inside the app's lifespan. Give that fake an async no-op `stop` (and `client=None`). That is
the only edit allowed to that test; don't add `getattr` guards to the shutdown loop for it.

### Tests (`tests/test_api.py`, next to `test_disconnect_keeps_data_and_reactivates_on_relink`)
Write one `FakeOwletClient` for these tests with: `__init__(self, email=None, password=None,
region="world", **kwargs)`, async `connect`, `discard_password`, `tokens` property, async
`read_all`/`read_once` that `await asyncio.sleep(3600)`, and async `close` that sets
`self.closed = True`. Monkeypatch `app.main.OwletClient` **and** `app.poller.OwletClient`.

1. `test_relink_keeps_saved_poll_interval`: `start_poller=True`, no accounts at boot. Link → PATCH
   `poll_interval_seconds=10` → link again with the same email. Assert the one live poller in
   `app.state.owlet_state["pollers"]` has `interval_seconds == 10`, and the first fake client has
   `closed is True`.
2. `test_desktop_relink_after_disconnect_restores_password_and_region`: desktop settings
   (`_test_settings(desktop_mode=True, database_path=...)`), `start_poller=False`. Link with
   region `"world"` → `POST /api/accounts/{id}/disconnect` → link again with password `"pw2"`,
   region `"europe"`. Assert `store.get_account(id)` has `owlet_password == "pw2"` and
   `region == "europe"`.
3. `test_server_relink_never_stores_password`: same flow without desktop mode →
   `owlet_password is None`.
4. `test_unlink_closes_the_owlet_client`: `start_poller=True`; link; `DELETE /api/accounts/{id}`;
   assert the fake client's `closed is True` and the pollers list is empty.

Desktop-mode tests use a `client_for` context. After T8 the base URL changes, so write these
tests with `client_for` (not a raw `TestClient`) and they keep working.

### Done when
New tests pass and the full suite is green.

---

## T5. The custom low-O2 notification can't miss a second dip

### Problem
`Poller._check_custom_alert` (`app/poller.py` ~lines 181–216) updates `_last_alert_o2` even when
the 10-minute rate limit swallows a crossing. Example: dip at 0:00 (notified), recover at 0:02,
dip again at 0:05 (rate-limited) and stay low for an hour → **never notified**, because no later
reading counts as a crossing. Also, after T3 one poller serves several socks, so this state must be
per serial.

### Steps
1. Add to `app/poller.py`:
   ```python
   CUSTOM_ALERT_MIN_INTERVAL_SECONDS = 600

   @dataclass
   class _LowO2Watch:
       last_o2: float | None = None
       pending: bool = False          # crossed below, not yet notified
       last_alert_at: float = float("-inf")
   ```
   (`from dataclasses import dataclass`.)
2. In `Poller.__init__`, delete `self._last_alert_o2` and `self._last_alert_at`; add
   `self._low_o2: dict[str, _LowO2Watch] = {}` and `self._clock = time.monotonic` (tests replace
   `_clock`). Grep `tests/` for `_last_alert` first: there were no uses at review time.
3. Replace the body of `_check_custom_alert` with this logic (keep the docstring and the
   `insert_custom_notification(...)` call's arguments exactly as now):
   ```python
   if self.account_id is None:
       return
   watch = self._low_o2.setdefault(reading.device_serial, _LowO2Watch())
   if is_offline_reading(reading) or reading.oxygen_saturation is None:
       watch.last_o2 = None
       watch.pending = False
       return
   value = float(reading.oxygen_saturation)
   previous = watch.last_o2
   watch.last_o2 = value
   try:
       account = await self.store.get_account(self.account_id)
   except KeyError:
       return
   prefs = account.get("dashboard_preferences") or {}
   threshold = prefs.get("o2_alert_threshold")
   if not isinstance(threshold, (int, float)) or threshold <= 0:
       watch.pending = False
       return
   if value >= threshold:
       watch.pending = False          # episode over
       return
   if previous is None or previous >= threshold:
       watch.pending = True           # a new crossing
   if not watch.pending:
       return                         # already notified for this episode
   now = self._clock()
   if now - watch.last_alert_at < CUSTOM_ALERT_MIN_INTERVAL_SECONDS:
       return                         # stays pending; fires once the window passes
   watch.pending = False
   watch.last_alert_at = now
   await self.store.insert_custom_notification(...same as today, using `value`...)
   ```

### Tests (`tests/test_api.py`, beside `test_custom_low_oxygen_alert_fires_once_per_crossing`, which must keep passing unchanged)
Use the same setup (real `ReadingStore`, threshold 90, `normalize_reading` helper), give each
reading a distinct `last_updated` (the notification table dedups on time), and drive the clock with
`clock = [0.0]; poller._clock = lambda: clock[0]`.

1. `test_custom_alert_fires_for_a_dip_that_started_inside_the_rate_limit`: t=0: 95, 89 (alert 1)
   → t=60: 95 → t=120: 89 (no alert) → t=300: 88 (no alert) → t=601: 88 (alert 2). Assert two
   `custom_low_oxygen` notifications.
2. `test_custom_alert_recovery_cancels_a_pending_dip`: t=0: 95, 89 (alert) → t=60: 95 → t=120: 89
   (pending) → t=180: 95 (cancel) → t=700: 95 → assert still 1 → t=800: 89 → assert 2.
3. `test_custom_alert_state_is_per_sock`: serial `A` dips at t=0 (alert), serial `B` dips at t=10
   → still alerts: 2 total, because each serial has its own rate limit.

### Done when
All four custom-alert tests pass and the full suite is green.

---

## T6. Warn that slow polling delays low-oxygen alerts

### Problem
Settings → "Update every" offers 1 min and 5 min, and says only "How often the live view
refreshes." It actually sets how often the **collector** reads the sock. A level change needs two
readings in a row (`ENTER_READINGS = 2` in `app/alerts.py`), so at 5 min a below-threshold alert
can take up to about 10 minutes. Only Owlet's own alarm flags act faster. The CLAUDE.md rule says
the alert path must never be weakened silently. Make it visible. Don't remove the options.

### Steps
1. `app/shell.py` (~line 563, the `pollIntervalSetting` row): change the label block to:
   ```html
   <div class="set-lab"><b>Update every</b><small>How often the sock is read. A low-oxygen
     alert needs two readings in a row, so slower settings delay it.</small>
     <small id="pollIntervalWarning" class="set-warn" hidden></small></div>
   ```
   Leave the `<select>` and its options as they are.
2. `app/static/pages/shell.js`: add a function near the other settings helpers (grep
   `pollIntervalSetting`; it's at ~lines 391 and 472):
   ```js
   function updatePollIntervalWarning(seconds) {
     var el = byId('pollIntervalWarning');
     if (!el) return;
     var s = Number(seconds) || 0;
     if (s < 60) { el.hidden = true; el.textContent = ''; return; }
     var worst = 2 * s;
     var label = worst >= 120 ? Math.round(worst / 60) + ' min' : worst + ' sec';
     el.textContent = 'At this setting a low-oxygen alert can take up to ' + label + ' to appear.';
     el.hidden = false;
   }
   ```
   Call it right after line 391 sets the select's value (pass the same value), and in the change
   handler at ~line 472 with `event.target.value`. Match the file's ES5 style (`var`, `function`).
3. `app/static/pages/shell-settings.css`: add `.set-warn { display: block; margin-top: 4px; color: VAR; }`.
   For VAR, grep `shell-settings.css` and `app/static/theme.css` for an existing amber/warning
   colour token (for example `--amber`, `--warn`) and reuse it. Don't invent a new colour.

### Tests (`tests/test_settings_page.py`)
Follow the existing tests there (they use `with_page_assets`). Assert the assembled Settings page
contains `id="pollIntervalWarning"`, the text `A low-oxygen alert needs two readings in a row`
(normalise whitespace if the existing tests do), and `updatePollIntervalWarning(`.

### Done when
Tests pass. If you can, run the app (`.venv/Scripts/python -m uvicorn app.main:app --host
127.0.0.1 --port 8888`), open Settings, pick 5 min, and check the warning reads "up to 10 min".
If you can't, say so.

---

## T7. Share links show one user's data; `/api/health` hides the DB path

### Problem
Every `/share/{token}/api/*` route in `app/main.py` (~lines 450–900 and `shared_widget` ~1297)
calls the store **without** `account_ids`, so a share link shows **every user's** data on a
multi-user server. Public `/api/health` also returns `database_path`.

### Design (fail closed)
- New optional setting `OWLET_SHARE_USER_EMAIL`. If set, the share link shows that user's
  accounts only.
- If unset: 0 users → legacy single-tenant install, show everything (unchanged); exactly 1 user →
  that user's accounts (unchanged for families); 2+ users → share routes return 404 and log a
  warning telling the operator to set `OWLET_SHARE_USER_EMAIL`.

### Steps
1. `app/config.py`: add
   `owlet_share_user_email: str | None = Field(default=None, alias="OWLET_SHARE_USER_EMAIL")`.
2. `app/auth_store.py`: add
   ```python
   async def list_user_ids(self, limit: int = 2) -> list[int]:
       await self.init()
       async with self._connect() as db:
           cursor = await db.execute("SELECT id FROM users ORDER BY id LIMIT ?", (limit,))
           return [int(row[0]) for row in await cursor.fetchall()]
   ```
3. `app/main.py`, inside `create_app`:
   ```python
   async def _share_scope() -> list[int] | None:
       """Accounts a share link may show. None = all (only before any user exists)."""
       email = (settings.owlet_share_user_email or "").strip()
       if email:
           owner = await auth_store.get_user_by_email(email)
           if owner is None:
               logger.warning("OWLET_SHARE_USER_EMAIL=%s matches no user; share link disabled", email)
               raise HTTPException(status_code=404)
           user_id = int(owner["id"])
       else:
           ids = await auth_store.list_user_ids(limit=2)
           if not ids:
               return None
           if len(ids) > 1:
               logger.warning(
                   "OWLET_SHARE_TOKEN is set but this server has several users; set "
                   "OWLET_SHARE_USER_EMAIL to choose whose data the share link shows"
               )
               raise HTTPException(status_code=404)
           user_id = ids[0]
       return [int(a["id"]) for a in await store.list_accounts(user_id=user_id)]
   ```
   Both warnings would otherwise be logged on every share request. Log each only once per process:
   keep a `share_warned: set[str]` next to `state` in `create_app` and skip the `logger.warning`
   when its key (`"no-owner"` / `"several-users"`) is already in it. Still raise the 404 every time.
4. In **every** share data route, call `ids = await _share_scope()` right after
   `_require_share_token(...)` and pass `account_ids=ids` to each store call, matching what the
   signed-in twin route passes:
   `shared_devices`, `shared_readings`, `shared_summary`, `shared_insights` (both
   `get_analysis_readings` and `exclude_challenge_readings`), `shared_rollups` (same two),
   `shared_notifications`, `shared_oxygen_challenges`, `shared_oxygen_challenge`
   (`get_oxygen_challenge(challenge_id, account_ids=ids)`), and `shared_widget`
   (`_widget_payload(store, hours=..., device=..., account_ids=ids)`). `shared_health` and
   `shared_dashboard` return no data and need no scope. Grep `@app.get("/share/` to be sure you
   covered every route.
5. **Check the empty-list case.** A user with zero accounts gives `ids == []`. For each store
   method above, read how it treats `account_ids=[]`. It must return nothing, not everything
   (`list_devices` already does `if account_ids is not None and not account_ids: return []`). Fix
   any that don't, in `store.py`, with that same early return. The signed-in routes have the same
   exposure through `_scope`, so this protects them too.
6. `/api/health`: add `request: Request` as the first parameter, and include `database_path` only
   when `await current_user(request)` is not None. Otherwise leave the key out. `data.js` reads it
   only on signed-in pages (grep `health.database_path`, ~line 1178).
7. `.env.example`: under `OWLET_SHARE_TOKEN`, add:
   ```
   # On a server with several user logins, choose whose data the share link shows
   # (the share link is disabled until this is set):
   # OWLET_SHARE_USER_EMAIL=you@example.com
   ```

### Tests (`tests/test_api.py` / `tests/test_tenancy.py`)
1. `test_share_link_with_several_users_is_disabled_until_owner_is_set`: two users, each with an
   account and one reading (different serials). With only `owlet_share_token` set,
   `/share/{token}/api/devices` → 404. With `owlet_share_user_email` = user A's email → 200 and
   only A's serial in devices, readings and widget.
2. `test_share_link_owner_without_accounts_sees_nothing`: share email set to a user with no
   accounts, while another user has data → devices `[]`, readings `[]`.
3. `test_health_hides_database_path_when_signed_out`: anonymous → no `database_path` key;
   signed in → key present.
4. The existing share tests (`test_api_lists_and_filters_devices`,
   `test_share_link_serves_read_only_dashboard_and_api_without_basic_auth`) must still pass
   unchanged. They have exactly one user, who adopts the seeded accounts.

### Done when
New tests and the existing share tests pass; the full suite is green.

---

## T8. Desktop mode rejects foreign Host headers (DNS rebinding)

### Problem
In desktop mode `current_user` treats **every** request as the local admin (`app/auth_routes.py`
~line 52), and `desktop_origin_guard` only checks POST, PUT, PATCH and DELETE. A malicious web page
using DNS rebinding (its domain re-pointed at 127.0.0.1) could read `GET /api/readings` from the
sidecar on port 8877. Browsers send the attacker's hostname in `Host`, so checking `Host` blocks
this.

### Steps
1. `app/main.py`, module level near the other constants:
   ```python
   # The desktop sidecar is only ever addressed by loopback names; anything
   # else is a DNS-rebinding page and must not inherit desktop's implicit admin.
   DESKTOP_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})


   def _host_name(host_header: str) -> str:
       host = host_header.strip().lower()
       if host.startswith("["):          # [::1]:8877
           return host.split("]", 1)[0] + "]"
       return host.rsplit(":", 1)[0] if ":" in host else host
   ```
2. Inside `create_app`, right after `desktop_origin_guard`, add a middleware that reads
   `settings.desktop_mode` **per request** (tests flip that flag after the app is built; see the
   `desktop_app` fixture in `tests/test_alerts.py`). So don't use Starlette's
   `TrustedHostMiddleware`, which is configured once:
   ```python
   @app.middleware("http")
   async def desktop_host_guard(request: Request, call_next):
       if settings.desktop_mode and _host_name(request.headers.get("host", "")) not in DESKTOP_HOSTS:
           return JSONResponse({"detail": "Host not allowed"}, status_code=403)
       return await call_next(request)
   ```
3. `tests/conftest.py`: change `client_for` to `TestClient(app, base_url="http://127.0.0.1:8877")`.
   Every test builds its client through `client_for` (no test mentions `testserver`), so desktop
   tests keep working, and nothing else depends on the host name. If any test then fails, look
   for hard-coded `http://testserver` URLs or `Location` assertions. Fix the test only for that
   reason.
4. Confirm the real desktop callers use a loopback host: grep `desktop/src-tauri/src` for
   `SERVER_ADDR` and `8877` (`main.rs` uses `("127.0.0.1", 8877)`, `autostart.rs` builds
   `http://127.0.0.1:8877/`). Nothing to change there.

### Tests (`tests/test_auth.py`, near the other desktop-mode tests)
`test_desktop_mode_rejects_foreign_host_headers`: desktop settings like the existing desktop tests.
With `client_for(app)`: `GET /api/health` → 200; with `headers={"host": "evil.example:8877"}` →
403; `"localhost:8877"` → 200; `"[::1]:8877"` → 200. Then a non-desktop app with
`headers={"host": "evil.example"}` → 200.

### Done when
The new test passes and the full suite is green.

---

## T9. Bad input returns 400, not 500

### Problems (verified)
- `PATCH /api/accounts/{id}` with `NaN` or `Infinity` in `dashboard_preferences`
  (`o2_alert_threshold`, `o2_warn_threshold`, `o2_critical_threshold`, `tz_offset_minutes`) → 500,
  because `int(nan)` raises. Python's JSON parser accepts `NaN`/`Infinity`.
- `POST /api/oxygen-challenges` with an unparseable `start_time` → 500 (care events correctly
  return 400).
- A challenge whose end is before its start is accepted and silently becomes zero-length.
- Challenge `label`/`notes` have no length limit.

### Steps (`app/main.py`)
1. Module-level helper:
   ```python
   def _finite_number(value: object) -> bool:
       return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
   ```
   In `_public_dashboard_preferences_patch`, replace `isinstance(raw_threshold, (int, float))`,
   `isinstance(raw_bound, (int, float))` and `isinstance(raw_offset, (int, float))` with
   `_finite_number(...)`. A non-finite value is then silently ignored, like any other invalid
   value in that function.
2. Module-level helper for challenge times (`parse_time` is in `app/oxygen_challenges.py`; import
   it):
   ```python
   def _challenge_time(value: object, field: str) -> datetime:
       if not isinstance(value, str) or not value.strip():
           raise HTTPException(status_code=400, detail=f"{field} is required")
       try:
           moment = parse_time(value.strip())
       except (TypeError, ValueError) as exc:
           raise HTTPException(status_code=400, detail=f"Invalid {field}") from exc
       return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
   ```
3. `create_oxygen_challenge`: validate `start = _challenge_time(start_time, "start_time")`; if
   `end_time` is a non-empty string, `end = _challenge_time(end_time, "end_time")` and, if
   `end < start`, raise 400 `"end_time must not be before start_time"`. Still pass the
   **original strings** to `store.create_oxygen_challenge` (it parses them itself; keeps the stored
   format unchanged). Cap `label` at 120 characters and `notes` at 2000 (`str(...)[:120]`).
4. `update_oxygen_challenge`: keep the result of the ownership `get_oxygen_challenge(...)` call
   (`current = await ...`). Work out the effective values:
   `eff_start = _challenge_time(start_time or current["start_time"], "start_time")`;
   `eff_end = None if clear_end_time else (_challenge_time(end_time, "end_time") if end_time else (current.get("end_time") and _challenge_time(current["end_time"], "end_time")))`.
   If `eff_end is not None and eff_end < eff_start` → 400 as above. Do these checks inside the
   existing `try` so the `KeyError` → 404 mapping still works, and let `HTTPException` propagate.
   Check the real key names in what `get_oxygen_challenge` returns before writing this (grep
   `_row_to_oxygen_challenge` or similar in `store.py`). Apply the same caps to `label`/`notes`
   when present.

### Tests (`tests/test_api.py`)
- PATCH with raw body `'{"dashboard_preferences":{"o2_warn_threshold":NaN,"tz_offset_minutes":Infinity}}'`
  (`content=..., headers={"content-type": "application/json"}`) → 200, and neither key stored.
- POST challenge `{"start_time": "not a date"}` → 400; `{"start_time": "...10:00Z", "end_time": "...09:00Z"}` → 400;
  a valid one → 200.
- PATCH an existing challenge's `end_time` to before its start → 400.
- POST a challenge with a 100,000-character label → stored label is 120 characters.

### Done when
New tests pass and the full suite is green.

---

## T10. Docker trusts forwarded IPs only from the proxy

### Problem
`Dockerfile` starts uvicorn with `--proxy-headers --forwarded-allow-ips=*`. If the container port
is reachable directly (not only through nginx), any client can send `X-Forwarded-For` and dodge
the per-IP limits in `app/ratelimit.py` (login, sign-up).

### Steps
1. `Dockerfile`: delete `"--forwarded-allow-ips=*"` from `CMD` (keep `"--proxy-headers"`), and add
   above `CMD`:
   ```dockerfile
   # Which proxy addresses may set X-Forwarded-For. uvicorn reads this env var
   # when the flag is absent. Set it to your reverse proxy's IP or subnet.
   ENV FORWARDED_ALLOW_IPS=127.0.0.1,::1
   ```
   (Checked during planning: the installed uvicorn's `--help` says `--forwarded-allow-ips`
   "Defaults to the $FORWARDED_ALLOW_IPS environment variable if available, or '127.0.0.1,::1'".)
2. `README.md`: in the Docker / reverse-proxy section (grep `reverse proxy`, ~line 72), add one
   short paragraph: behind nginx/Caddy in another container, set `FORWARDED_ALLOW_IPS` to the
   proxy's address or Docker network (for example `172.16.0.0/12`). Use `*` only if the
   container's port is not published to the network. Put a clearly marked **upgrade note** there:
   existing setups behind a proxy container must now set it. Without it the app ignores the proxy's
   headers, so (a) it thinks every request is plain http and the login cookie loses its `Secure`
   flag (`set_session_cookie` in `app/auth_routes.py` reads `request.url.scheme`), and (b) all
   visitors count as one IP, so five failed logins lock everyone out for the limit window.
3. Put the same upgrade note in the task report so the owner can copy it into release notes.

### Done when
The Dockerfile and README changes are in. No tests (no Docker on this machine). Say that the
image wasn't built.

---

## T11. Optional switch to turn sign-ups off

### Problem
`/signup` is always open. On an internet-facing server anyone can create a login, and the **first**
user to sign up takes over accounts created before user logins existed (`_adopt_orphan_accounts`
in `app/auth_store.py`), for example one created from `OWLET_EMAIL`.

### Decision
Default stays **on** (no change for existing installs). Operators can set `ALLOW_SIGNUP=false`.
Signing up always stays possible while **no user exists**, so a fresh server can't lock itself out.

### Steps
1. `app/config.py`: `allow_signup: bool = Field(default=True, alias="ALLOW_SIGNUP")`.
2. `app/auth_routes.py`:
   ```python
   async def _signup_open(request: Request) -> bool:
       if _settings(request).allow_signup:
           return True
       return not await _auth(request).list_user_ids(limit=1)
   ```
   (`list_user_ids` comes from T7.)
   - `signup_form`: add a `request: Request` parameter; if not open →
     `RedirectResponse("/login", status_code=303)`.
   - `signup` (POST): first line after the rate limit → if not open, raise
     `HTTPException(status_code=403, detail="Sign-ups are turned off on this server")`.
   - `login_form`: pass `allow_signup=await _signup_open(request)` to `auth_pages.login_page`.
3. `app/auth_pages.py` `login_page`: add a parameter `allow_signup: bool = True`. In the
   non-desktop branch, set `signup_line = ""` when `allow_signup` is False. Desktop behaviour
   unchanged.
4. `.env.example` and `README.md` (near the other env settings):
   `# ALLOW_SIGNUP=false   # recommended on an internet-facing server once your own login exists`.

### Tests (`tests/test_auth.py`)
- `ALLOW_SIGNUP` off and one user exists: `GET /signup` → 303 to `/login`;
  `POST /auth/signup` → 403; the login page HTML doesn't contain `href="/signup"`.
- Off and **no** users: `POST /auth/signup` works (303 to `/`).
- Default (on): the existing sign-up tests are unchanged.

### Done when
New tests pass and the full suite is green.

---

## T12. Lint clean and the test-temp note (do this last)

### Steps
1. `pyproject.toml`, below `[tool.ruff.lint]`:
   ```toml
   [tool.ruff.lint.flake8-bugbear]
   # FastAPI's dependency markers are meant to be called in defaults.
   extend-immutable-calls = [
     "fastapi.Depends", "fastapi.Query", "fastapi.Path", "fastapi.Form",
     "fastapi.Body", "fastapi.File", "fastapi.Header", "fastapi.Cookie",
   ]
   ```
2. Run `.venv/Scripts/python -m ruff check app tests --fix`. That fixes the `UP017`
   (`timezone.utc` → `UTC`) and the one import-order finding. Look at the diff: it should only
   touch imports and `timezone.utc`. Then `ruff check app tests` must print `All checks passed!`.
   If any `B008` remains, read it. If it's a FastAPI marker not in the list, add it; otherwise fix
   the code.
3. `.gitignore`: add `.pytest-tmp/`.
4. `CLAUDE.md`, in the Commands block, add a comment line:
   `# if pytest fails with WinError 5 on pytest-of-<user>, add: -p no:cacheprovider --basetemp=.pytest-tmp`.
   In the same block, replace the stale `≈230 tests` with the real count from step 5.
5. Full suite, node tests and ruff once more.

### Done when
Ruff is clean, all tests pass, and the commit contains only lint/config changes.

---

## Final check (after T12)

Run and paste the summary lines in the final report:
```bash
.venv/Scripts/python -m pytest -q -p no:cacheprovider --basetemp=.pytest-tmp
```
```bash
node --test tests/widget_alerts.test.cjs
```
```bash
.venv/Scripts/python -m ruff check app tests
```
`cargo test` in `desktop/src-tauri` (if T2 was done).

Then a smoke run: start
`.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8888`, sign in, and confirm
`GET /api/alert-state` contains `collector_status`. List anything you couldn't verify (Docker
image, real Owlet sign-in failure, two real socks).

## Decisions the owner may want to revisit

- **T1:** a failed read while connected retries at the normal interval. Only connect and sign-in
  failures back off, capped at 60 s and 30 min. "Sign-in needed" is raised only after three login
  failures in a row, so with the backoff it appears roughly 20–30 s after a genuinely dead login.
- **T2:** a signed-out or unreachable collector is a real fault (`collector`) on the desktop, not
  an informational line.
- **T3:** on accounts with two or more socks, an extra sock isn't watched by the alert engine until
  it reports fresh data in the current run (so a retired sock can't keep the desktop un-armed).
  Its readings are still stored. T3 stops early if any page mixes readings from several socks.
- **T8:** desktop mode answers only to loopback host names. Running the desktop build with
  `HOST=0.0.0.0` to view from another device on the LAN will get 403.
- **T10 (also):** the same upgrade drops the login cookie's `Secure` flag until
  `FORWARDED_ALLOW_IPS` is set.
- **T7:** with 2+ users and no `OWLET_SHARE_USER_EMAIL`, share links switch off (fail closed)
  instead of showing everything.
- **T10:** existing Docker deployments behind a proxy container must now set
  `FORWARDED_ALLOW_IPS`.
- **T11:** sign-up stays on by default.
- **T6:** slow intervals get a warning, not a cap.
