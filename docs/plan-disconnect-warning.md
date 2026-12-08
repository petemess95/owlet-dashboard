# Plan: amber-style "sock disconnected" warning

Status: implemented. Safety-critical area (alert path): every change here is
additive; no existing low-O2 threshold, timing or snooze behaviour may change, and no
disconnect state may ever silence or mislabel a real low-O2 alert.

## Goal

When a sock that was reporting stops reporting (explicit disconnect / sock-off / base-station-off
flag, or silence past the stale timeout) and stays that way for a grace period (default 90 s,
configurable 30-300 s), raise an amber-level, snoozable warning with its own reason
(`disconnected`) on every alert surface (widget, overlay, tray, desktop sound). It clears
automatically when a fresh reading arrives. It is never raised for an Owlet cloud / internet /
sign-in fault (those keep their own reporting). Default on, but only once every surface
renders it correctly (see "Delivery").

## Decisions

Resolved in review:

1. Grace default: **90 s** (covers foot-to-dock transitions through sock-off).
2. Re-notify: **no new timer.** Acknowledge already expires after `ACK_MAX_SECONDS` (600 s),
   so an unresolved disconnect re-alerts after 10 min. Document this, don't add a second rule.
3. Expiry: **stays until reconnect** (or until silenced). It does *not* reuse the 600 s
   `SIGNAL_LOST_SECONDS` expiry, which stays for the in-alert dropout path only. After the
   600 s `signal_lost` window expires, fall through to the `disconnected` amber warning
   rather than dropping to `"none"` while the sock is still gone.
4. Desktop "monitoring stopped" notice: **keep**, restricted to server-unreachable,
   collector `retrying` and `needs_signin` (the cases the new warning deliberately skips).
5. Sound for a disconnect warning (amber is silent today, see Design 3): **repeating chime**
   (distinct from the red alarm), respecting game mode and alarm volume. A red alarm must
   always preempt the chime cleanly without conflating audio state.
6. Base station off (`vitals_frozen`): **counts** as disconnected (no monitoring is
   happening). Note that `FrozenVitalsDetector` (`app/quality.py`) already waits
   `FROZEN_AFTER_SECONDS = 90 s` before flagging `vitals_frozen`, so base-station-off
   warnings fire at `90 s + disconnect_grace` (~180 s by default).
7. Use **"Sock not reporting"** for the warning, with a short checklist for sock placement,
   battery, and base station where space allows.

## Current behaviour (from code)

- `app/quality.py:is_offline_reading` flags offline rows: charging, `sock_disconnected`,
  `sock_off`, `vitals_frozen` (base station off), zero/negative HR or SpO2.
- `app/alerts.py:DeviceAlertTracker.observe` (~317-327): offline during an active alert enters
  `signal_lost` (600 s window, `SIGNAL_LOST_SECONDS`); offline with no alert just resets
  streaks. Stale = no new reading for `stale_after` (default 60 s, 30-300 via
  `alert_stale_seconds`, floor `2*poll+15` in `effective_stale_after`). Staleness is computed
  lazily from `last_new_reading_mono` / `last_observed_mono`; `observe()` is not called at all
  when the Owlet fetch fails.
- `sock_reporting` defaults to `True`; `AlertMonitor.expect_devices` creates placeholder
  trackers for socks that never reported.
- Snapshot `as_dict` (~524-549) reports `level/reason/stale/signal_lost`; reasons today:
  `below_threshold`, `owlet_flag`, `recovering`, `signal_lost`, `test`.
- Acknowledge/snooze (`_UserAlerts`, `_device_levels`, `_device_broke_through`, `_update_ack`)
  compare **levels only**: a device breaks through only by reaching a higher rank; an
  acknowledge lasts until the level is `none` + `ACK_GRACE_SECONDS`, capped at 600 s.
- `resolve_alert_timing` returns a tuple indexed positionally by callers (`main.py:972`);
  pref validation table at `main.py:~1330`; settings UI row at `shell.js:591`.
- Clients choose copy from the `signal_lost` flag, not `reason`. Amber without `signal_lost`
  renders as "Oxygen warning" / "Low oxygen" in `widget_page.py` (~623), overlay
  (`desktop/src-tauri/ui-placeholder/overlay.html` ~223-228) and tray tooltip (`tray.rs:42`).
- Desktop sound: `alert_loop.rs:apply_ui` starts the alarm on red only; amber calls
  `stop_alarm()`. The browser plays no alert sound.
- Desktop `DisconnectNoticeTracker` (`alert_loop.rs` ~158-291): one-shot toast after
  `disconnect_notice_minutes` (default 0 = off); already suppressed while `state.level != "none"`.
- Desktop hold logic (`recent_alert`, `unreachable_state`, `held_through_restart`) treats any
  recent amber/red as an alert to hold as "Signal lost" for 10 min if the server goes away.
- Today page (`now.js` ~1750-1794) does not read alert state; it already has its own
  "sock has lost its signal" / "Sock off" banner.

## Design

### 1. Server alert engine (`app/alerts.py`)

- New tracker fields:
  - `has_reported: bool = False`, set **only in `observe()` step 4** when a live vitals
    sample is accepted (`sock_reporting = True`) — **not** in `_accept_sample()`, because
    `_observe_charging()` also calls `_accept_sample()`. Placeholder, never-reported, and
    docked-on-startup trackers never warn.
  - `_offline_since: float | None` (monotonic), set in `observe()` on the first explicit
    offline reading in an outage, excluding charging and **including during an active O2 alert**,
    so that if repeated offline packets keep `stale == False` through the 600 s `signal_lost`
    window, the post-expiry fallback still has an onset time. Also **evaluate
    fresh disconnect status flags (`SOCK_OFF` / `SOCK_DISCON_ALRT`) before the `source_stale`
    early return** using status-timestamp freshness (leaving the existing O2 vitals freshness
    and charging freshness rules untouched), so Smart Sock 2 payloads with a fresh `SOCK_OFF`
    flag alongside a cached/stale `OXYGEN_LEVEL` timestamp still start the grace period
    immediately. Clear `_offline_since` on charging or when a fresh distinct live sample
    meets the same "newer distinct sample" rule used to end signal loss.
  - `disconnect_grace: float` passed into `observe()` like `stale_after`.
- Derive the warning in `as_dict()` (time-based, like `is_signal_lost`), **not** only in
  `observe()`, because silence produces no `observe()` call:
  first compute the **effective O2 level** after the existing hold rules run
  (`o2_level = self.level if signal_lost else "none" if (stale or expired) else self.level`).
  `quiet_since = _offline_since` if set, else the last accepted live sample time plus
  `stale_after`. Cached packets cannot move that deadline.
  Warn when `has_reported`, not `charging`, `o2_level == "none"` (covering **both**
  `signal_lost` expiry paths: explicit offline packets via `expired`, and complete silence
  via `stale` where `self.level` may still be `"red"` and `_disconnect_expired()` is false),
  `quiet_since` is set, and `now - quiet_since >= disconnect_grace`.
  The warning outputs `level="amber"`, `reason="disconnected"`, and `disconnected: true`.
  Clients use the `disconnected` flag to select the warning copy. Compute this in the
  snapshot to keep it out of the streak and threshold machinery. Include
  `"disconnected": False` in `_test_device()` for schema parity.
- O2 precedence: a disconnect while amber/red stays `signal_lost`, unchanged. Once the
  600 s `signal_lost` window expires, fall through to the `disconnected` amber warning
  (Decision 3) while the sock remains gone.
- Collector faults: the engine does not know collector status. Pass or store per-account
  collector status **and account-level read failures** on `AlertMonitor` and apply
  suppression inside `_devices()` — not only in `state()` — so `state()`, `snooze()`, and
  `acknowledge()` all see the same filtered device list. Drop the `disconnected` warning for
  accounts whose collector is `starting`/`retrying`/`needs_signin`, for accounts with any
  failed account read (`account_read_failures > 0`, starting from the **first** failed poll
  so a 5-minute poll interval cannot fire `disconnected` before the 3rd-poll `retrying`
  threshold), and for devices with `read_failures > 0`. Keep the existing `retrying`
  threshold unchanged for display. Those cases keep `stale` and the desktop notice.
- **Silence must be reason-aware.** An oxygen alert must sound when a sock returns
  below threshold after its disconnect warning was silenced. Store disconnect Snooze and Acknowledge by account,
  device and warning identity. Keep them separate from O2 silence so a returning O2
  alert fires normally, including at amber. The aggregate `_RANK` comparison stays
  as-is for O2.
  A disconnect warning on another sock leaves an existing O2 acknowledgement in force.
  **Independent O2 recovery deadline (and deadline-first check):** in `_update_ack`,
  check whether the existing `ack_until()` deadline has already expired (`now >= until`)
  **before** updating or clearing `recovered_at` for the current poll — otherwise a new
  amber alert arriving on the first poll after the 180 s recovery grace clears `recovered_at`
  and stretches the ack back to 600 s. In addition, never let a `disconnected`-only alert
  reset `recovered_at` on an O2 acknowledgement: when an ack covers any `o2` device, drive
  `recovered_at` from the `o2` level (ignoring `disconnected`-only devices) so an
  intervening disconnect cannot extend an O2 ack past its 180 s recovery grace.
  The reverse case (O2 ack recovering, then disconnect inside the 180 s grace) stays silenced;
  accepted, documented, tested.
- New prefs via a **separate** resolver `resolve_disconnect_warning(prefs) -> (enabled, seconds)`;
  do not grow the `resolve_alert_timing` tuple. `alert_disconnect_enabled` (default true),
  `alert_disconnect_seconds` (default 90, clamp 30-300 via `clamp_setting_seconds`).
  Keep `disconnect_grace` independent of `effective_stale_after` so a high poll interval
  does not delay explicit `sock_off`/`sock_disconnected`; document that the silence path
  naturally takes `effective_stale_after + disconnect_grace`.

### 2. API (`app/main.py`)

- In `/api/alert-state`, include per-device `reason="disconnected"` and `disconnected: true`
  for warnings. Set the top-level `disconnected` flag when any device has a warning, as
  with `signal_lost`. Aggregate `level/active_level` honours it via the device level.
- **Client-capability gate for open tabs:** gate emitting `disconnected` as `level="amber"`
  on an explicit opt-in query parameter (e.g. `?supports=disconnected`) sent by the updated
  widget and desktop clients. Unversioned/old open browser tabs that keep polling
  `/api/alert-state` across a server upgrade continue to see `level="none"` for disconnects
  instead of mislabelling them as "Oxygen warning".
- **Scope disconnect-only Snooze and Acknowledge to the warning the user saw.** Send the
  account, device, and warning identity with the POST. Apply the silence only if that
  disconnect warning still matches. If an O2 alert has appeared before the POST arrives,
  it remains active. Apply the same scope to the desktop's immediate local silence.
- Pass/sync per-account collector status and account-level read failures into `AlertMonitor`
  so `_devices()` filters consistently across `state`, `snooze`, and `acknowledge` (see 1).
- Settings save path (~1330 table): validate both new prefs.

### 3. Desktop (Rust, `desktop/src-tauri/src/`)

- `alert_loop.rs`: pass `?supports=disconnected` on `/api/alert-state` and parse `disconnected`
  on `AlertState`/`DeviceAlertState`. Device pick order: `signal_lost`
  first, then O2-driving device, then `disconnected`. In `apply_ui`, drive **both copy and
  sound from the selected driving device** (`dev.disconnected == Some(true)`), not the
  top-level `state.disconnected`: for active amber whose selected device is `disconnected`,
  play the repeating chime (Decision 5) instead of `stop_alarm()`, ensuring a red alarm
  always preempts the chime cleanly; when another sock has an O2 amber, O2 wins selection
  and does not play the disconnect chime; red behaviour unchanged.
- Game mode (`gamemode.rs`): confirm flash target and chime suppression rules for it.
- `armed.rs`: verdict unchanged; add a test that a disconnect warning does not mark the
  app "not armed" beyond what stale/sock-off already does.
- `tray.rs` / `tray_icon.rs` show an amber icon and the tooltip "Owlet — Sock not reporting".
- `overlay.rs` and `ui-placeholder/overlay.html` use the selected device's `disconnected`
  flag to show "Sock not reporting" and "Check sock placement, battery, and base station".
- Hold logic (`recent_alert`, `unreachable_state`, `held_through_restart`):
  - Only O2 alerts qualify for a hold. Track the held device and level for recovery checks.
  - **Never let a disconnect amber release a held O2 red alarm:** in `held_through_restart`,
    do not release a held O2 alert merely because `server_level != "none"` if the server's
    only non-none level is a `disconnected` warning (or a lower-rank level without fresh
    recovery evidence for the held sock). Keep holding until the held sock reports fresh
    O2/recovery evidence or the hold window expires.
    Apply this guard to outage and restart holds. During uninterrupted polling, switch
    from signal-loss red to disconnect amber when the server's existing hold expires.
  - When the server becomes unreachable during a disconnect warning, show "Dashboard server
    not responding" and use the existing fault notice behavior.
- `DisconnectNoticeTracker`: limit to server-unreachable, collector `retrying` /
  `needs_signin`, and **device-scoped read failures (`d.read_failures > 0`)** so a single
  failing sock on a multi-sock account whose collector stays `ok` still gets a fault notice
  even though Python suppresses `disconnected` for it. Align multi-account collector status
  with Python suppression so one faulted account behaves consistently across both sides.
  When the server is unreachable, use the effective O2 hold level to decide when the
  fault notice timer can start. The notice is muted while effective `level != "none"`.
  `settings.rs` changes the `disconnect_notice_minutes` default from 0 to 5 because it
  covers collector and server faults.

### 4. UI

- `widget_page.py`: pass `?supports=disconnected` when polling `/api/alert-state`. Drive
  display from the selected driving device (`signal_lost` -> O2-driving -> `disconnected`):
  for `d.disconnected`, show an amber pill with "Sock not reporting" and the overlay
  checklist. Hide stale SpO2. Apply the `wasAlerting` failed path (~549) to O2 alerts only.
- Today page (`now.js` ~1750-1794): already has a banner; only align wording with the
  widget. Grep anchors, do not read the whole file.
- Settings (`shell.js` ~591 table, `shell.py`): enable switch + grace seconds next to the
  stale-timeout setting. "This PC" (`shell-desktop-settings.js`): new default for the notice.

### 5. Docs

- README "Not a medical alarm": disconnect warnings are best-effort; they are suppressed
  during Owlet/internet outages, which are reported separately.
- Add "Sock not reporting" to the status table in `desktop/README.md` (~186).

## Delivery

One PR for engine + API + fixtures + every client (widget, overlay, tray, desktop sound),
**plus** the `?supports=disconnected` client-capability gate on `/api/alert-state` so even
already-open browser tabs left running across a server upgrade never render a disconnect as
"Oxygen warning". If it must be split, land the engine with `alert_disconnect_enabled`
defaulting to **false** and flip the default in the PR that finishes the clients.

## Tests

- `tests/test_alerts.py`:
  - no warning before grace; warning at grace; clears on fresh distinct sample; replayed old
    sample does not clear;
  - silence path (no `observe()` calls) reaches the warning via `as_dict` alone after
    `effective_stale_after + disconnect_grace`;
  - charging, placeholder (`expect_devices`), never-reported, and docked-on-startup trackers
    excluded (`has_reported` not set by `_observe_charging`);
  - `sock_off`, `sock_disconnected`, and `vitals_frozen` start the same grace period.
    **Fresh `SOCK_OFF` / `SOCK_DISCON_ALRT` alongside a stale `OXYGEN_LEVEL` timestamp**
    still starts the grace period immediately;
  - O2 precedence: disconnect during amber/red stays `signal_lost`; after the 600 s
    `signal_lost` window expires, falls through to `disconnected` amber in **both** expiry
    paths: repeated offline packets keeping `stale == False` throughout the hold, **and**
    active red followed by complete silence (no packets at all);
  - **acknowledge disconnect, sock returns below threshold (amber and red): O2 alert breaks
    through**; same for snooze;
  - a second sock develops a disconnect warning while the first sock's red O2 alert is
    acknowledged. The first sock's acknowledgement stays in force;
  - **acknowledged O2 recovers, intervening disconnect occurs, then new O2 amber arrives
    after the 180 s recovery grace (including when skipping any quiet poll at expiry): O2
    ack has expired and does NOT silence the new O2 amber**;
  - acknowledged O2 recovering then disconnect within 180 s grace stays silenced (documented);
  - collector `retrying` / `needs_signin`, **first whole-account read failure** (before the
    3-poll `retrying` threshold), and `read_failures > 0` produce no `disconnected`, and
    `snooze()` / `acknowledge()` during a fault do not create spurious silences;
  - clamping and disable of the new prefs; `disconnect_grace` independent of stale floor.
- `tests/test_api.py` covers the `/api/alert-state` payload (`reason`, `disconnected`),
  **old-widget / new-server compatibility** (disconnect amber requires
  `?supports=disconnected`), preference validation, and account scoping.
  For both Snooze and Acknowledge, read a disconnect warning, raise a red O2 alert before
  sending the disconnect-only POST, and verify that red stays active.
- `tests/test_alert_state_fixtures.py`: add disconnect payloads (plain, acknowledged,
  collector-faulted, **mixed-device O2 amber + disconnected sock**), regenerate
  `tests/fixtures/alert_state/payloads.json`, Rust parses them.
- `tests/widget_alerts.test.cjs` and `tests/browser.test.cjs` verify "Sock not reporting"
  for a disconnect and O2 copy when an O2 alert and a disconnect warning coexist. Use a
  fake clock to verify that the warning appears at grace and clears on reconnect.
- Rust: `apply_ui` sound decision for disconnected amber vs. **mixed-device O2 amber +
  disconnected sock** (no disconnect chime over O2 amber); "Sock not reporting" in the
  overlay and tray tooltip; **held red alarm is NOT released by another sock's
  disconnect amber during restart**; ordinary server fault behavior when the server goes
  away during a disconnect warning; **device-scoped
  `read_failures > 0` triggers a fault notice even when `collector_status == "ok"`**; notice
  limited to fault cases.
  During uninterrupted polling, verify that the signal-loss red alarm gives way to
  disconnect amber when the server's existing hold expires.
- Run: targeted pytest first, then full pytest, `ruff check`, `node --test tests/*.test.cjs`,
  `cargo test`.

## Risks

- **Morning sock removal** can trigger the warning if the sock stays off the dock past
  the grace period. Snooze and Acknowledge can silence it.
- Silencing interaction with O2 alerts (finding 1): the reason-aware break-through is the
  safety-critical part of this change; review it separately.
- Mislabelling as low oxygen if any client lags: mitigated by Delivery.
- An Owlet or internet outage can look like a sock outage. Collector-status suppression
  keeps these faults on the existing fault path.
- Touching shared Python/Rust fixtures: both sides change in one PR.
- Must not alter O2 thresholds, timing or the signal-lost path.

## Suggested order (within the one PR)

1. Engine fields, derivation, reason-aware silence + `test_alerts.py`.
2. Collector-status suppression, API payload, prefs + `test_api.py`; fixtures.
3. Rust: parsing, sound, overlay/tray copy, hold logic, notice restriction + `cargo test`.
4. Widget + Today wording + settings controls + node tests.
5. Docs; full test run.
