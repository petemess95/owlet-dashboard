use std::collections::{BTreeMap, VecDeque};
use std::sync::atomic::Ordering;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::{AppHandle, Manager};

use crate::armed::{
    first_fault, pending_verdict, prune_history, set_execution_state, verdict, want_keep_awake, watchdog_decision,
    KeepAwake, VerdictInputs, Watch,
};
use crate::audio::{
    audio_status, endpoint_facts, start_alarm, start_disconnect_chime, stop_alarm, stop_red_alarm,
};
use crate::gamemode::Chime;
use crate::http::http_json;
use crate::overlay::{
    hide_overlay, overlay_payload, pick_targets, show_overlays, snooze_seconds_of, update_overlay_text,
};
use crate::tray::{armed_tooltip, set_snooze_label, set_tooltip};
#[cfg(test)]
use crate::tray::tooltip_for;
use crate::{log_line, Shell};

const ALERT_POLL: Duration = Duration::from_secs(2);
const FAILS_BEFORE_GIVING_UP: u32 = 3;
const ENDPOINT_CHECK_INTERVAL: Duration = Duration::from_secs(10);
/// How long a server outage after an alert keeps warning in amber (matches the
/// sidecar's SIGNAL_LOST_SECONDS), so a dead server can't flash forever.
const SIGNAL_LOST_WINDOW: Duration = Duration::from_secs(600);

/// Narrow desktop view of /api/alert-state. Decode fields independently:
/// absent, null, and mistyped fields all become None, while false stays Some(false).
/// Unknown fields are ignored. A non-object response behaves like an empty object.
pub(crate) struct AlertState {
    pub(crate) collecting: Option<bool>,
    pub(crate) collector_status: Option<String>,
    pub(crate) recording_fault: Option<bool>,
    pub(crate) poll_interval_seconds: Option<u64>,
    level: Option<String>,
    pub(crate) active_level: Option<String>,
    pub(crate) signal_lost: Option<bool>,
    pub(crate) disconnected: Option<bool>,
    pub(crate) snoozed: Option<bool>,
    pub(crate) acknowledged: Option<bool>,
    pub(crate) message: Option<String>,
    awake_event_id: Option<i64>,
    snooze_seconds: Option<u64>,
    snooze_seconds_left: Option<u64>,
    ack_seconds_left: Option<u64>,
    devices: Option<Vec<DeviceAlertState>>,
}

impl AlertState {
    pub(crate) fn from_json(value: &Value) -> Self {
        let flag = |key| value.get(key).and_then(Value::as_bool);
        let text = |key| value.get(key).and_then(Value::as_str).map(String::from);
        let seconds = |key| value.get(key).and_then(Value::as_u64);
        Self {
            collecting: flag("collecting"),
            collector_status: text("collector_status"),
            recording_fault: flag("recording_fault"),
            poll_interval_seconds: seconds("poll_interval_seconds"),
            level: text("level"),
            active_level: text("active_level"),
            signal_lost: flag("signal_lost"),
            disconnected: flag("disconnected"),
            snoozed: flag("snoozed"),
            acknowledged: flag("acknowledged"),
            message: text("message"),
            awake_event_id: value.get("awake_event_id").and_then(Value::as_i64),
            snooze_seconds: snooze_seconds_of(value),
            snooze_seconds_left: seconds("snooze_seconds_left"),
            ack_seconds_left: seconds("ack_seconds_left"),
            // Preserve array positions, even for malformed entries: the
            // original consumers still counted them and could pick the first.
            devices: value.get("devices").and_then(Value::as_array).map(|devices| {
                devices.iter().map(DeviceAlertState::from_json).collect()
            }),
        }
    }

    fn devices(&self) -> &[DeviceAlertState] {
        self.devices.as_deref().unwrap_or_default()
    }

    pub(crate) fn real_devices(&self) -> impl Iterator<Item = &DeviceAlertState> {
        self.devices().iter().filter(|device| device.device_serial.as_deref() != Some("TEST"))
    }

    fn driving_index(&self) -> Option<usize> {
        let active = self.active_level.as_deref().unwrap_or("none");
        let alerting = matches!(active, "amber" | "red");
        let level = if alerting { active } else { self.level.as_deref().unwrap_or("none") };
        let devices = self.devices();
        let driving = |d: &DeviceAlertState| {
            level != "none" && d.level.as_deref() == Some(level)
                && (!alerting || d.disconnect_silenced != Some(true))
        };
        devices.iter().position(|d| driving(d) && d.signal_lost == Some(true))
            .or_else(|| devices.iter().position(|d| driving(d) && d.disconnected != Some(true)))
            .or_else(|| devices.iter().position(driving))
            .or_else(|| (!devices.is_empty()).then_some(0))
    }

    fn o2_level(&self) -> &str {
        if self.disconnected != Some(true) {
            return self.level.as_deref().unwrap_or("none");
        }
        self.devices().iter().filter(|d| d.disconnected != Some(true))
            .filter_map(|d| d.level.as_deref()).max_by_key(|level| rank(level)).unwrap_or("none")
    }
}

#[derive(Clone, Debug, PartialEq, serde::Deserialize, serde::Serialize)]
pub(crate) struct DisconnectScope {
    account_id: u64,
    device_serial: String,
    disconnect_id: String,
}

pub(crate) struct HeldDevice {
    account_id: u64,
    device_serial: String,
    recorded_at: Option<String>,
}

pub(crate) struct DeviceAlertState {
    account_id: Option<u64>,
    pub(crate) device_serial: Option<String>,
    pub(crate) account_name: Option<String>,
    level: Option<String>,
    pub(crate) signal_lost: Option<bool>,
    pub(crate) disconnected: Option<bool>,
    disconnect_id: Option<String>,
    disconnect_silenced: Option<bool>,
    collector_status: Option<String>,
    read_failures: Option<u64>,
    recorded_at: Option<String>,
    pub(crate) sock_reporting: Option<bool>,
    pub(crate) stale: Option<bool>,
    pub(crate) charging: Option<bool>,
    pub(crate) age_seconds: Option<f64>,
    pub(crate) spo2: Option<i64>,
    pub(crate) heart_rate: Option<i64>,
}

impl DeviceAlertState {
    pub(crate) fn from_json(value: &Value) -> Self {
        let flag = |key| value.get(key).and_then(Value::as_bool);
        let text = |key| value.get(key).and_then(Value::as_str).map(String::from);
        let integer = |key| value.get(key).and_then(Value::as_i64);
        Self {
            account_id: value.get("account_id").and_then(Value::as_u64),
            device_serial: text("device_serial"),
            account_name: text("account_name"),
            level: text("level"),
            signal_lost: flag("signal_lost"),
            disconnected: flag("disconnected"),
            disconnect_id: text("disconnect_id"),
            disconnect_silenced: flag("disconnect_silenced"),
            collector_status: text("collector_status"),
            read_failures: value.get("read_failures").and_then(Value::as_u64),
            recorded_at: text("recorded_at"),
            sock_reporting: flag("sock_reporting"),
            stale: flag("stale"),
            charging: flag("charging"),
            age_seconds: value.get("age_seconds").and_then(Value::as_f64),
            spo2: integer("spo2"),
            heart_rate: integer("heart_rate"),
        }
    }

    fn disconnect_scope(&self) -> Option<DisconnectScope> {
        if self.disconnected != Some(true) {
            return None;
        }
        Some(DisconnectScope {
            account_id: self.account_id?,
            device_serial: self.device_serial.clone()?,
            disconnect_id: self.disconnect_id.clone()?,
        })
    }

    fn held_device(&self) -> Option<HeldDevice> {
        Some(HeldDevice {
            account_id: self.account_id?,
            device_serial: self.device_serial.clone()?,
            recorded_at: self.recorded_at.clone(),
        })
    }
}

pub(crate) struct AppliedState {
    pub(crate) key: String,
    pub(crate) level: String,
    pub(crate) o2_device: Option<HeldDevice>,
    pub(crate) disconnect: Option<DisconnectScope>,
    pub(crate) snoozed_until: Option<Instant>,
    pub(crate) ack_until: Option<Instant>,
    /// When the server last answered; bounds the unreachable warning.
    pub(crate) last_seen: Option<Instant>,
    /// A restarted server is answering without data while amber/red is held
    /// (see `held_through_restart`).
    pub(crate) holding: bool,
}

/// Alert-thread state behind the armed verdict, keep-awake and watchdog.
#[derive(Default)]
struct ArmedTracker {
    /// Last good /api/alert-state.
    last_state: Option<AlertState>,
    last_collecting: bool,
    keep_awake: KeepAwake,
    restarts: VecDeque<Instant>,
    last_audio_error: Option<String>,
    cap_logged: bool,
    cached_endpoints: Option<(Instant, Result<crate::audio::EndpointFacts, String>)>,
    last_alarm_device: String,
    last_unmute: bool,
}

#[derive(Clone, Debug)]
struct DeviceSilence {
    account_name: Option<String>,
    quiet_since: Option<Instant>,
    notified: bool,
}

/// Tracks live-monitored sock devices and emits a one-time notice if
/// monitoring goes silent for `threshold_minutes` while `level == "none"`.
#[derive(Default)]
pub(crate) struct DisconnectNoticeTracker {
    monitored: BTreeMap<(u64, String), DeviceSilence>,
    server_quiet_since: Option<Instant>,
    server_notified: bool,
}

impl DisconnectNoticeTracker {
    pub(crate) fn on_poll(
        &mut self,
        state: Option<&AlertState>,
        applied_level: &str,
        threshold_minutes: u8,
        now: Instant,
    ) -> Vec<(String, String)> {
        if threshold_minutes == 0 {
            *self = Self::default();
            return Vec::new();
        }
        let threshold = Duration::from_secs(u64::from(threshold_minutes) * 60);
        let Some(state) = state else {
            if applied_level != "none" || self.monitored.is_empty() {
                self.server_quiet_since = None;
                return Vec::new();
            }
            let since = *self.server_quiet_since.get_or_insert(now);
            if !self.server_notified && now.saturating_duration_since(since) >= threshold {
                self.server_notified = true;
                return vec![(
                    "Owlet monitoring stopped".into(),
                    format!("Dashboard server not responding for {threshold_minutes} min."),
                )];
            }
            return Vec::new();
        };
        self.server_quiet_since = None;
        self.server_notified = false;

        if state.collecting != Some(true) {
            self.monitored.clear();
            return Vec::new();
        }
        let devices: BTreeMap<_, _> = state.real_devices().filter_map(|d| {
            Some(((d.account_id.unwrap_or_default(), d.device_serial.clone()?), d))
        }).collect();
        let fault = |d: &DeviceAlertState| {
            match d.collector_status.as_deref().or(state.collector_status.as_deref()) {
                Some("needs_signin") => Some("Owlet sign-in needed"),
                Some("retrying") => Some("Can't reach Owlet"),
                _ if d.read_failures.unwrap_or(0) > 0 => Some("Can't read the sock from Owlet"),
                _ => None,
            }
        };
        for (key, d) in &devices {
            if d.charging == Some(true) && d.disconnected != Some(true) {
                self.monitored.remove(key);
                continue;
            }
            let reporting = fault(d).is_none()
                && d.sock_reporting == Some(true)
                && d.stale != Some(true)
                && d.disconnected != Some(true);
            if reporting {
                let account_name = d.account_name.clone();
                self.monitored.insert(
                    key.clone(),
                    DeviceSilence { account_name, quiet_since: None, notified: false },
                );
            }
        }

        let multi = self.monitored.len() > 1;
        let mut notices = Vec::new();
        for (key, entry) in &mut self.monitored {
            let reason = devices.get(key).and_then(|d| fault(d));
            let Some(reason) = reason else {
                entry.quiet_since = None;
                entry.notified = false;
                continue;
            };
            if applied_level != "none" {
                entry.quiet_since = None;
                continue;
            }
            let since = *entry.quiet_since.get_or_insert(now);
            if !entry.notified && now.saturating_duration_since(since) >= threshold {
                entry.notified = true;
                let prefix = if multi {
                    entry
                        .account_name
                        .as_deref()
                        .filter(|s| !s.is_empty())
                        .map(|s| format!("{s}: "))
                        .unwrap_or_default()
                } else {
                    String::new()
                };
                notices.push(("Owlet monitoring stopped".to_string(), format!("{prefix}{reason}")));
            }
        }
        notices
    }
}

pub(crate) fn alert_loop(app: AppHandle) {
    let mut failures: u32 = 0;
    let mut tracker = ArmedTracker::default();
    let mut chime = crate::gamemode::ChimeMemory::default();
    let mut disconnect_notice = DisconnectNoticeTracker::default();
    loop {
        // (awake_event_id, active_level) of this poll, only when it succeeded.
        let mut chime_poll: Option<(Option<i64>, String)> = None;
        let generation = app.state::<Shell>().snooze_generation.load(Ordering::SeqCst);
        let polled = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            match http_json("GET", "/api/alert-state?supports=disconnected", None) {
                Ok(payload) => {
                    let state = AlertState::from_json(&payload);
                    if failures >= FAILS_BEFORE_GIVING_UP {
                        // The widget may be showing a webview error page from
                        // while the server was down: reload it.
                        if let Some(w) = app.get_webview_window("widget") {
                            let _ = w.eval("location.reload()");
                        }
                    }
                    failures = 0;
                    if let Some(secs) = state.snooze_seconds {
                        let old = app.state::<Shell>().snooze_seconds.swap(secs, Ordering::SeqCst);
                        if old != secs {
                            set_snooze_label(&app, secs);
                        }
                    }
                    apply_state(&app, &state, &payload, generation);
                    chime_poll = Some((
                        state.awake_event_id,
                        state.active_level.as_deref().unwrap_or("none").to_string(),
                    ));
                    tracker.last_state = Some(state);
                }
                Err(err) => {
                    failures += 1;
                    if failures == FAILS_BEFORE_GIVING_UP {
                        log_line(&format!("alert-state unreachable: {err}"));
                    }
                    if failures >= FAILS_BEFORE_GIVING_UP {
                        let shell = app.state::<Shell>();
                        if let Some(mut applied) = shell.poll_state(generation) {
                            applied.holding = recent_alert(&applied, Instant::now());
                            let mut state = unreachable_state(&applied, Instant::now());
                            state["snooze_seconds"] = json!(shell.snooze_secs());
                            apply_ui(&app, &AlertState::from_json(&state), &state, &mut applied);
                        };
                    }
                }
            }
        }));
        if polled.is_err() {
            log_line("alert poll/apply panicked");
            app.state::<Shell>().set_armed_verdict(serde_json::json!({
                "armed": false,
                "problems": [{ "code": "server", "text": "Alert loop recovered from an error" }],
            }));
        }
        // After the alert has been applied, so these checks never delay it.
        // A panic here must not stop the alert loop; it reports "not armed".
        let checked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| armed_tick(&app, &mut tracker, failures)));
        if checked.is_err() {
            log_line("armed check panicked");
            app.state::<Shell>().set_armed_verdict(serde_json::json!({
                "armed": false,
                "problems": [{ "code": "server", "text": "Checking alert status" }],
            }));
        }
        // Also after the alert: fullscreen detection (read by the next poll)
        // and the awake chime, which never plays during an alarm.
        let after = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let detected = &app.state::<Shell>().game_detected;
            let next = crate::gamemode::next_detection(
                detected.load(Ordering::SeqCst),
                crate::overlay::overlay_showing() || crate::gamemode::foreground_is_ours(),
                crate::gamemode::detect_fullscreen,
            );
            detected.store(next, Ordering::SeqCst);
            if let Some((id, level)) = &chime_poll {
                let quiet = level == "none" && !crate::audio::alarm_active();
                match chime.on_poll(*id, quiet) {
                    Chime::Play if crate::audio::play_chime() => {
                        log_line(&format!("awake chime played (event {})", id.unwrap_or_default()))
                    }
                    Chime::Play | Chime::SkipBusy => log_line("awake chime skipped: alert or alarm active"),
                    Chime::No => {}
                }
            }
            let notice_minutes = app
                .state::<crate::settings::DesktopSettings>()
                .get()
                .disconnect_notice_minutes;
            let reachable = failures < FAILS_BEFORE_GIVING_UP;
            let notice_state = if reachable { tracker.last_state.as_ref() } else { None };
            let now = Instant::now();
            let shell = app.state::<Shell>();
            let applied = shell.applied.lock().unwrap_or_else(|e| e.into_inner());
            let applied_level = if recent_alert(&applied, now) && (!reachable || applied.holding) {
                applied.level.clone()
            } else {
                notice_state.and_then(|s| s.level.clone()).unwrap_or_else(|| "none".into())
            };
            drop(applied);
            let notices = disconnect_notice.on_poll(notice_state, &applied_level, notice_minutes, now);
            if !notices.is_empty() {
                let mut chime_played = false;
                for (title, body) in notices {
                    log_line(&format!("disconnect notice: {body}"));
                    crate::commands::native_toast(&app, title, body);
                    if !chime_played && !crate::audio::alarm_active() {
                        crate::audio::play_chime();
                        chime_played = true;
                    }
                }
            }
        }));
        if after.is_err() {
            log_line("game detection or chime panicked");
        }
        std::thread::sleep(ALERT_POLL);
    }
}

/// One poll's keep-awake, watchdog and armed-verdict work. Runs on the alert
/// thread (keep-awake belongs to the calling thread) and never blocks for
/// more than the bounded audio query.
fn armed_tick(app: &AppHandle, t: &mut ArmedTracker, failures: u32) {
    let settings = app.state::<crate::settings::DesktopSettings>().get();
    let reachable = failures < FAILS_BEFORE_GIVING_UP;
    let state = if reachable { t.last_state.as_ref() } else { None };
    let collecting_now = state.map(|s| s.collecting == Some(true));

    // Keep-awake: held while collecting and the setting is on; an outage
    // keeps the last decision. Only calls Windows on a change.
    let want = want_keep_awake(settings.keep_awake, collecting_now, t.last_collecting);
    if let Some(c) = collecting_now {
        t.last_collecting = c;
    }
    let held = t.keep_awake.update(want, set_execution_state);

    // Watchdog: restart a dead (or never-ours) sidecar, spaced and capped.
    let now = Instant::now();
    prune_history(&mut t.restarts, now);
    let decision = watchdog_decision(failures, crate::sidecar_running(app), &t.restarts, now);
    if decision == Watch::Restart {
        t.cap_logged = false;
        t.restarts.push_back(now);
        log_line("watchdog: dashboard server unreachable; restarting sidecar");
        match crate::spawn_sidecar(app) {
            Ok(()) => crate::commands::native_toast(
                app,
                "Owlet Dashboard".into(),
                "The dashboard server stopped and was restarted.".into(),
            ),
            Err(err) => log_line(&format!("watchdog: sidecar restart failed: {err}")),
        }
    } else if decision == Watch::Capped {
        if !t.cap_logged {
            log_line("watchdog: restart cap reached");
            t.cap_logged = true;
        }
    } else {
        t.cap_logged = false;
    }

    let audio = audio_status();
    let refresh_endpoints = t.cached_endpoints.as_ref().map_or(true, |(ts, _)| {
        now.saturating_duration_since(*ts) >= ENDPOINT_CHECK_INTERVAL
    }) || settings.alarm_device != t.last_alarm_device
        || settings.unmute_on_red != t.last_unmute
        || audio.using_fallback
        || crate::audio::alarm_active();
    let endpoints = if refresh_endpoints {
        let fresh = endpoint_facts();
        t.last_alarm_device = settings.alarm_device.clone();
        t.last_unmute = settings.unmute_on_red;
        t.cached_endpoints = Some((now, fresh.clone()));
        fresh
    } else {
        t.cached_endpoints.as_ref().expect("checked above").1.clone()
    };
    let err = endpoints.as_ref().err().cloned();
    if err.is_some() && err != t.last_audio_error {
        log_line(&format!("armed: audio check failed: {}", err.as_deref().unwrap_or("")));
    }
    t.last_audio_error = err;

    let v = if reachable && t.last_state.is_none() {
        pending_verdict()
    } else {
        verdict(&VerdictInputs {
            state,
            failures,
            endpoints: &endpoints,
            audio: &audio,
            alarm_device: &settings.alarm_device,
            unmute_on_red: settings.unmute_on_red,
            collecting: collecting_now.unwrap_or(t.last_collecting),
            keep_awake_held: held,
            watchdog_capped: decision == Watch::Capped,
        })
    };
    app.state::<Shell>().set_armed_verdict(v);
}

fn recent_alert(applied: &AppliedState, now: Instant) -> bool {
    applied.last_seen.is_some_and(|seen| now.saturating_duration_since(seen) < SIGNAL_LOST_WINDOW)
        && matches!(applied.level.as_str(), "amber" | "red")
}

fn rank(level: &str) -> u8 {
    match level {
        "red" => 2,
        "amber" => 1,
        _ => 0,
    }
}

pub(crate) fn unreachable_state(applied: &AppliedState, now: Instant) -> Value {
    let had_alert = recent_alert(applied, now);
    let snoozed = had_alert && applied.snoozed_until.is_some_and(|until| now < until);
    let acked = had_alert && applied.ack_until.is_some_and(|until| now < until);
    let held_level = if had_alert { applied.level.as_str() } else { "none" };
    let active_level = if had_alert && !snoozed && !acked { held_level } else { "none" };
    json!({
        "level": held_level,
        "active_level": active_level,
        "signal_lost": had_alert,
        "snoozed": snoozed,
        "acknowledged": acked,
        "message": "Dashboard server not responding",
        "devices": [],
    })
}

/// While amber or red is held, a server that answers without knowing anything
/// (a restarted sidecar: no devices, or a collector still starting, retrying or
/// needing sign-in) must not clear it. Returns the state to show instead: the
/// held level as signal lost, until a device reports fresh evidence or
/// SIGNAL_LOST_WINDOW has passed since the server last reported real data.
/// Snooze and acknowledge stay the local ones (the new server has lost them).
fn held_through_restart(applied: &mut AppliedState, state: &AlertState, now: Instant) -> Option<Value> {
    let devices = state.devices();
    let held = applied.o2_device.as_ref();
    let same_device = |d: &DeviceAlertState| held.is_some_and(|h| {
        d.account_id == Some(h.account_id) && d.device_serial.as_deref() == Some(h.device_serial.as_str())
    });
    let fresh = devices.iter().any(|d| {
        if d.stale != Some(false) || d.disconnected == Some(true) || d.signal_lost == Some(true) {
            return false;
        }
        held.map_or(true, |h| {
            same_device(d) && d.sock_reporting == Some(true) && d.recorded_at > h.recorded_at
        })
    });
    let collector = devices.iter().find(|d| same_device(d)).and_then(|d| d.collector_status.as_deref())
        .or(state.collector_status.as_deref()).unwrap_or("ok");
    let blind = devices.is_empty() || matches!(collector, "starting" | "retrying" | "needs_signin");
    let server_o2 = state.o2_level();
    if rank(server_o2) >= rank(&applied.level) || fresh || !(blind || applied.holding) {
        applied.holding = false;
        return None;
    }
    if !recent_alert(applied, now) {
        applied.holding = false;
        return None;
    }
    applied.holding = true;
    let mut held = unreachable_state(applied, now);
    held["message"] = json!("Dashboard server restarting");
    Some(held)
}

fn apply_state(app: &AppHandle, state: &AlertState, payload: &Value, generation: u64) {
    let shell = app.state::<Shell>();
    let Some(mut applied) = shell.poll_state(generation) else { return };
    if let Some(mut held) = held_through_restart(&mut applied, state, Instant::now()) {
        // last_seen is not refreshed, so the hold stays bounded.
        held["snooze_seconds"] = json!(shell.snooze_secs());
        held["collector_status"] = payload.get("collector_status").cloned().unwrap_or(Value::Null);
        apply_ui(app, &AlertState::from_json(&held), &held, &mut applied);
        return;
    }
    applied.level = state.o2_level().into();
    applied.o2_device = state.driving_index().and_then(|i| state.devices()[i].held_device())
        .filter(|_| applied.level != "none");
    applied.last_seen = Some(Instant::now());
    applied.snoozed_until = if applied.level != "none" && state.snoozed == Some(true) {
        Some(Instant::now() + Duration::from_secs(state.snooze_seconds_left.unwrap_or(0)))
    } else {
        None
    };
    applied.ack_until = if applied.level != "none" && state.acknowledged == Some(true) {
        Some(Instant::now() + Duration::from_secs(state.ack_seconds_left.unwrap_or(0)))
    } else {
        None
    };
    apply_ui(app, state, payload, &mut applied);
}

fn apply_ui(app: &AppHandle, state: &AlertState, payload: &Value, applied: &mut AppliedState) {
    let active = state.active_level.as_deref().unwrap_or("none").to_string();
    let index = state.driving_index();
    let dev = index.map(|i| &state.devices()[i]);
    applied.disconnect = if active == "amber" { dev.and_then(DeviceAlertState::disconnect_scope) } else { None };
    // Overlay and tray icon still consume JSON. Forward the original device
    // and payload, including fields outside the desktop alert contract.
    let device_payload = index.and_then(|i| payload.get("devices")?.get(i));
    // Tell the controller poller (short lock, never blocks on XInput).
    crate::controller::publish(&active);
    // Game behaviour from the previous poll's detection; only ever widens
    // the flash target.
    let settings = app.state::<crate::settings::DesktopSettings>().get();
    let detected = app.state::<Shell>().game_detected.load(Ordering::SeqCst);
    let game = crate::gamemode::game_behaviour(&settings.game_mode, detected);

    if active == "amber" || active == "red" {
        if active == "red" {
            start_alarm(|| app.state::<crate::settings::DesktopSettings>().get());
        } else if disconnect_chime(&active, dev, game) {
            stop_red_alarm();
            start_disconnect_chime(|| settings.clone());
        } else {
            stop_alarm();
        }
        let targets = pick_targets(app, crate::gamemode::flash_target_for(game, &settings.flash_target));
        if !targets.is_empty() {
            let mut key = active.clone();
            for t in &targets {
                key += &format!("|{},{}|{}x{}|{}", t.pos.x, t.pos.y, t.size.width, t.size.height, t.border);
            }
            let shown: Vec<_> = targets.iter().map(|t| (*t, overlay_payload(payload, device_payload, *t))).collect();
            let changed = applied.key != key;
            if changed {
                show_overlays(app, &shown);
                applied.key = key;
            } else {
                update_overlay_text(app, &shown);
            }
        }
    } else {
        let changed = applied.key != "none";
        if changed {
            hide_overlay(app);
            applied.key = "none".into();
        }
        stop_alarm();
    }
    let fault = first_fault(&app.state::<Shell>().armed_verdict());
    set_tooltip(app, &armed_tooltip(state, dev, fault.as_deref()));
    // After the alarm and overlay: amber/red makes the widget clickable and
    // opaque. Only queues window calls (never waits on the main thread), and
    // a panic here can't stop the alert loop.
    let widget = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        crate::widget::alert_override(app, &active);
    }));
    if widget.is_err() {
        log_line("widget alert override panicked");
    }
    // Last of all: queues the tray icon change, never waits, never panics out.
    let icon = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        crate::tray_icon::update(app, payload, device_payload);
    }));
    if icon.is_err() {
        log_line("tray icon update panicked");
    }
    // Only queues a main-thread call, and only on a change of game behaviour.
    let was = app.state::<Shell>().game_behaviour.swap(game, Ordering::SeqCst);
    let sized = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        crate::gamemode::sync_widget(app, was, game, &settings.widget_size);
    }));
    if sized.is_err() {
        log_line("game mode widget resize panicked");
    }
}

fn disconnect_chime(active: &str, dev: Option<&DeviceAlertState>, game: bool) -> bool {
    active == "amber" && !game && dev.is_some_and(|d| d.disconnected == Some(true))
}

#[cfg(test)]
pub(crate) fn alert_state_fixtures() -> Value {
    serde_json::from_str(include_str!("../../../tests/fixtures/alert_state/payloads.json")).unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::overlay::Target;
    use std::sync::{mpsc, Arc};
    use tauri::{PhysicalPosition, PhysicalSize};

    #[test]
    fn snooze_rejects_old_results_and_allows_the_next_poll_even_if_post_failed() {
        let shell = Shell::default();
        let generation = shell.snooze_generation.load(Ordering::SeqCst);
        shell.applied.lock().unwrap().key = "red".into();
        shell.snooze(|applied| applied.key.clear());
        assert!(shell.poll_state(generation).is_none());
        let generation = shell.snooze_generation.load(Ordering::SeqCst);
        let mut applied = shell.poll_state(generation).unwrap();
        assert!(applied.key.is_empty());
        applied.key = "red".into();
    }

    #[test]
    fn poll_started_during_snooze_post_is_also_rejected() {
        let shell = Arc::new(Shell::default());
        let (posting, during_post) = mpsc::channel();
        let (started, poll_started) = mpsc::channel();
        let poll_shell = shell.clone();
        let poll = std::thread::spawn(move || {
            during_post.recv().unwrap();
            let generation = poll_shell.snooze_generation.load(Ordering::SeqCst);
            started.send(()).unwrap();
            poll_shell.poll_state(generation).is_some()
        });
        shell.snooze(|applied| {
            applied.key.clear();
            posting.send(()).unwrap();
            poll_started.recv().unwrap();
        });
        assert!(!poll.join().unwrap());
    }

    #[test]
    fn disconnection_after_an_alert_warns_in_amber_and_respects_snooze_expiry() {
        let now = Instant::now();
        for level in ["amber", "red"] {
            let applied = AppliedState {
                key: level.into(),
                level: level.into(),
                o2_device: None,
                disconnect: None,
                snoozed_until: Some(now + Duration::from_secs(15)),
                ack_until: None,
                last_seen: Some(now),
                holding: false,
            };
            let state = unreachable_state(&applied, now);
            assert_eq!(state["active_level"], "none");
            assert_eq!(state["signal_lost"], true);
            let state = unreachable_state(&applied, now + Duration::from_secs(15));
            assert_eq!(state["active_level"], level);
            assert_eq!(state["message"], "Dashboard server not responding");
        }
    }

    #[test]
    fn disconnection_warning_expires_after_the_signal_lost_window() {
        let now = Instant::now();
        let applied = AppliedState {
            key: "red".into(),
            level: "red".into(),
            o2_device: None,
            disconnect: None,
            snoozed_until: None,
            ack_until: None,
            last_seen: Some(now),
            holding: false,
        };
        let just_before = unreachable_state(&applied, now + SIGNAL_LOST_WINDOW - Duration::from_secs(1));
        assert_eq!(just_before["active_level"], "red");
        let after = unreachable_state(&applied, now + SIGNAL_LOST_WINDOW);
        assert_eq!(after["active_level"], "none");
        assert_eq!(after["signal_lost"], false);
        assert_eq!(after["message"], "Dashboard server not responding");
    }

    #[test]
    fn disconnection_after_an_alert_respects_acknowledge_until_expiry() {
        let now = Instant::now();
        let applied = AppliedState {
            key: "none".into(),
            level: "red".into(),
            o2_device: None,
            disconnect: None,
            snoozed_until: None,
            ack_until: Some(now + Duration::from_secs(120)),
            last_seen: Some(now),
            holding: false,
        };
        let acked = unreachable_state(&applied, now + Duration::from_secs(60));
        assert_eq!(acked["active_level"], "none");
        assert_eq!(acked["acknowledged"], true);
        assert_eq!(acked["signal_lost"], true);
        let expired = unreachable_state(&applied, now + Duration::from_secs(120));
        assert_eq!(expired["active_level"], "red");
        assert_eq!(expired["acknowledged"], false);
    }

    #[test]
    fn disconnection_without_an_alert_does_not_start_one() {
        let shell = Shell::default();
        let state = unreachable_state(&shell.applied.lock().unwrap(), Instant::now());
        assert_eq!(state["active_level"], "none");
        assert_eq!(state["signal_lost"], false);
    }

    #[test]
    fn signal_lost_payload_hides_held_vitals_and_names_server_disconnection() {
        let target = Target {
            pos: PhysicalPosition::new(0, 0),
            size: PhysicalSize::new(1920, 1080),
            border: true,
        };
        let state = json!({ "active_level": "amber", "signal_lost": true });
        let dev = json!({ "signal_lost": true, "spo2": 80, "account_name": "Baby" });
        let payload = overlay_payload(&state, Some(&dev), target);
        assert_eq!(payload["signal_lost"], true);
        assert!(payload["spo2"].is_null());
        let tooltip = tooltip_for(&AlertState::from_json(&state), Some(&DeviceAlertState::from_json(&dev)));
        assert_eq!(tooltip, "Owlet \u{2014} Signal lost");

        let shell = Shell::default();
        let mut applied = shell.applied.lock().unwrap();
        applied.level = "red".into();
        applied.last_seen = Some(Instant::now());
        let state = unreachable_state(&applied, Instant::now());
        let payload = overlay_payload(&state, None, target);
        assert_eq!(payload["level"], "red");
        assert_eq!(payload["message"], "Dashboard server not responding");
    }

    #[test]
    fn shell_applied_recovers_after_panic_poisoning() {
        let shell = Arc::new(Shell::default());
        let poisoned = shell.clone();
        let _ = std::thread::spawn(move || {
            let _guard = poisoned.applied.lock().unwrap();
            panic!("simulated UI panic while holding applied lock");
        })
        .join();
        let gen = shell.snooze_generation.load(Ordering::SeqCst);
        let guard = shell.poll_state(gen);
        assert!(guard.is_some());
    }

    fn reporting_state(serial: &str, name: &str) -> AlertState {
        AlertState::from_json(&json!({
            "collecting": true,
            "collector_status": "ok",
            "level": "none",
            "devices": [{
                "device_serial": serial,
                "account_name": name,
                "sock_reporting": true,
                "stale": false,
                "charging": false
            }]
        }))
    }

    #[test]
    fn disconnect_notice_disabled_or_never_reported_stays_silent() {
        let now = Instant::now();
        let mut tracker = DisconnectNoticeTracker::default();
        let live = reporting_state("A1", "Baby");
        assert!(tracker.on_poll(Some(&live), "none", 0, now).is_empty());
        let off = AlertState::from_json(&json!({
            "collecting": true,
            "level": "none",
            "devices": [{ "device_serial": "A1", "sock_reporting": false, "stale": true, "age_seconds": 600 }]
        }));
        assert!(tracker.on_poll(Some(&off), "none", 0, now + Duration::from_secs(600)).is_empty());

        // Startup with sock already off: never seen live reporting -> silent.
        let mut fresh = DisconnectNoticeTracker::default();
        assert!(fresh.on_poll(Some(&off), "none", 2, now).is_empty());
        assert!(fresh.on_poll(Some(&off), "none", 2, now + Duration::from_secs(300)).is_empty());
    }

    #[test]
    fn disconnect_notice_requires_a_collector_or_device_fault_and_resets_on_recovery() {
        let now = Instant::now();
        let mut tracker = DisconnectNoticeTracker::default();
        let live = reporting_state("A1", "Baby");
        assert!(tracker.on_poll(Some(&live), "none", 2, now).is_empty());

        let mut payload = json!({
            "collecting": true,
            "collector_status": "ok",
            "level": "none",
            "devices": [{ "device_serial": "A1", "account_name": "Baby", "sock_reporting": true, "stale": true }]
        });
        let stale = AlertState::from_json(&payload);
        assert!(tracker.on_poll(Some(&stale), "none", 2, now + Duration::from_secs(5)).is_empty());
        assert!(tracker.on_poll(Some(&stale), "none", 2, now + Duration::from_secs(150)).is_empty());

        payload["devices"][0]["read_failures"] = json!(1);
        let failed = AlertState::from_json(&payload);
        assert!(tracker.on_poll(Some(&failed), "none", 2, now + Duration::from_secs(160)).is_empty());
        let fired = tracker.on_poll(Some(&failed), "none", 2, now + Duration::from_secs(280));
        assert_eq!(fired.len(), 1);
        assert_eq!(fired[0].0, "Owlet monitoring stopped");
        assert_eq!(fired[0].1, "Can't read the sock from Owlet");
        // Subsequent polls during the same outage do not repeat.
        assert!(tracker.on_poll(Some(&failed), "none", 2, now + Duration::from_secs(300)).is_empty());

        // Recovery resets the tracker so a later collector fault can notify again.
        assert!(tracker.on_poll(Some(&live), "none", 2, now + Duration::from_secs(310)).is_empty());
        payload["collector_status"] = json!("needs_signin");
        let signin = AlertState::from_json(&payload);
        assert!(tracker.on_poll(Some(&signin), "none", 2, now + Duration::from_secs(320)).is_empty());
        let fired_again = tracker.on_poll(Some(&signin), "none", 2, now + Duration::from_secs(440));
        assert_eq!(fired_again.len(), 1);
        assert_eq!(fired_again[0].1, "Owlet sign-in needed");
    }

    #[test]
    fn disconnect_notice_ignores_charging_and_active_alerts() {
        let now = Instant::now();
        let mut tracker = DisconnectNoticeTracker::default();
        let live = reporting_state("A1", "Baby");
        assert!(tracker.on_poll(Some(&live), "none", 2, now).is_empty());

        // Charging removes the device cleanly and never notifies.
        let charging = AlertState::from_json(&json!({
            "collecting": true,
            "level": "none",
            "devices": [{ "device_serial": "A1", "sock_reporting": false, "charging": true }]
        }));
        assert!(tracker.on_poll(Some(&charging), "none", 2, now + Duration::from_secs(10)).is_empty());
        assert!(tracker.on_poll(Some(&charging), "none", 2, now + Duration::from_secs(600)).is_empty());

        // Active amber/red alert suppresses monitoring-loss notice.
        assert!(tracker.on_poll(Some(&live), "none", 2, now + Duration::from_secs(610)).is_empty());
        let amber = AlertState::from_json(&json!({
            "collecting": true,
            "level": "amber",
            "devices": [{ "device_serial": "A1", "sock_reporting": false, "stale": true, "age_seconds": 300.0 }]
        }));
        assert!(tracker.on_poll(Some(&amber), "amber", 2, now + Duration::from_secs(900)).is_empty());
    }

    #[test]
    fn disconnect_notice_fires_once_when_server_unreachable_while_quiet() {
        let now = Instant::now();
        let mut tracker = DisconnectNoticeTracker::default();
        let live = reporting_state("A1", "Baby");
        assert!(tracker.on_poll(Some(&live), "none", 3, now).is_empty());
        assert!(tracker.on_poll(None, "none", 3, now + Duration::from_secs(10)).is_empty());
        let fired = tracker.on_poll(None, "none", 3, now + Duration::from_secs(190));
        assert_eq!(fired.len(), 1);
        assert_eq!(fired[0].1, "Dashboard server not responding for 3 min.");
        assert!(tracker.on_poll(None, "none", 3, now + Duration::from_secs(300)).is_empty());
    }

    #[test]
    fn collector_notice_names_only_the_faulted_account() {
        let now = Instant::now();
        let mut tracker = DisconnectNoticeTracker::default();
        let mut state = json!({
            "collecting": true, "collector_status": "ok", "level": "none",
            "devices": [
                { "account_id": 1, "account_name": "A", "device_serial": "sock",
                  "collector_status": "ok", "sock_reporting": true },
                { "account_id": 2, "account_name": "B", "device_serial": "sock",
                  "collector_status": "ok", "sock_reporting": true },
            ],
        });
        tracker.on_poll(Some(&AlertState::from_json(&state)), "none", 1, now);
        state["collector_status"] = json!("retrying");
        state["devices"][1]["collector_status"] = json!("retrying");
        let fault = AlertState::from_json(&state);
        assert!(tracker.on_poll(Some(&fault), "none", 1, now).is_empty());
        let notices = tracker.on_poll(Some(&fault), "none", 1, now + Duration::from_secs(60));
        assert_eq!(notices, [("Owlet monitoring stopped".into(), "B: Can't reach Owlet".into())]);
    }

    fn held_red(now: Instant) -> AppliedState {
        AppliedState {
            key: "red".into(),
            level: "red".into(),
            o2_device: None,
            disconnect: None,
            snoozed_until: None,
            ack_until: None,
            last_seen: Some(now),
            holding: false,
        }
    }

    #[test]
    fn disconnect_warning_has_its_own_copy_icon_and_sound() {
        let fixtures = alert_state_fixtures();
        let warning = &fixtures["disconnected"];
        let amber = AlertState::from_json(warning);
        let i = amber.driving_index().unwrap();
        let dev = &amber.devices()[i];
        assert!(disconnect_chime("amber", Some(dev), false));
        assert!(!disconnect_chime("amber", Some(dev), true));
        assert!(!disconnect_chime("red", Some(dev), false));
        assert_eq!(tooltip_for(&amber, Some(dev)), "Owlet \u{2014} Sock not reporting");
        assert_eq!(
            crate::tray_icon::icon_choice(warning, Some(&warning["devices"][i])),
            crate::tray_icon::IconChoice::Disconnect,
        );
        let t = Target { pos: PhysicalPosition::new(0, 0), size: PhysicalSize::new(1920, 1080), border: false };
        let overlay = overlay_payload(warning, Some(&warning["devices"][i]), t);
        assert_eq!(overlay["disconnected"], true);
        assert!(overlay["spo2"].is_null());
        assert_eq!(overlay["disconnect"]["disconnect_id"], warning["devices"][i]["disconnect_id"]);

        let acked = AlertState::from_json(&fixtures["disconnected_ack"]);
        assert_eq!(acked.disconnected, Some(true));
        assert_eq!(acked.active_level.as_deref(), Some("none"));
        let fault = AlertState::from_json(&fixtures["disconnected_fault"]);
        assert_eq!(fault.disconnected, Some(false));
        let mixed = AlertState::from_json(&fixtures["mixed_amber"]);
        let dev = &mixed.devices()[mixed.driving_index().unwrap()];
        assert_eq!(dev.device_serial.as_deref(), Some("B1"));
        assert!(!disconnect_chime("amber", Some(dev), false));
    }

    #[test]
    fn disconnect_warning_cannot_release_outage_hold_but_follows_normal_signal_loss_expiry() {
        let now = Instant::now();
        let fixtures = alert_state_fixtures();
        let disconnect = AlertState::from_json(&fixtures["disconnected"]);
        let mut red = held_red(now);
        red.o2_device = Some(HeldDevice {
            account_id: 1, device_serial: "other".into(), recorded_at: None,
        });
        // With uninterrupted healthy polling, the server owns the handoff.
        assert!(held_through_restart(&mut red, &disconnect, now).is_none());
        // The previous outage poll started a hold. Another sock's warning or
        // a lower oxygen alert cannot replace it.
        red.holding = true;
        for fixture in ["disconnected", "mixed_amber"] {
            let s = AlertState::from_json(&fixtures[fixture]);
            assert_eq!(held_through_restart(&mut red, &s, now).unwrap()["active_level"], "red");
        }
        assert!(held_through_restart(&mut red, &disconnect, now + SIGNAL_LOST_WINDOW).is_none());

        // Losing the server during a disconnect starts the normal fault path.
        let mut warning = held_red(now);
        warning.level = disconnect.o2_level().into();
        let state = unreachable_state(&warning, now);
        assert_eq!(state["active_level"], "none");
        assert_eq!(state["signal_lost"], false);
        assert_eq!(state["message"], "Dashboard server not responding");
    }

    #[test]
    fn shared_fixtures_preserve_outage_and_restart_hold() {
        let fixtures = alert_state_fixtures();
        let now = Instant::now();
        let mut applied = held_red(now);
        let red = AlertState::from_json(&fixtures["red"]);
        applied.level = red.level.unwrap();

        let outage = unreachable_state(&applied, now + Duration::from_secs(6));
        assert_eq!(outage["active_level"], "red");
        assert_eq!(outage["signal_lost"], true);
        assert!(!applied.holding);

        for name in ["starting", "missing", "mistyped", "malformed_devices"] {
            let state = AlertState::from_json(&fixtures[name]);
            let held = held_through_restart(&mut applied, &state, now + Duration::from_secs(8))
                .unwrap_or_else(|| panic!("{name} cleared the restart hold"));
            assert_eq!(held["active_level"], "red", "{name}");
            assert_eq!(held["signal_lost"], true, "{name}");
            assert_eq!(held["message"], "Dashboard server restarting", "{name}");
            assert_eq!(applied.last_seen, Some(now), "{name}");
            assert!(applied.holding, "{name}");
        }

        for name in ["fresh", "sock_off", "unknown", "malformed_device_entries", "malformed_red"] {
            let mut recovering = held_red(now);
            recovering.holding = true;
            let state = AlertState::from_json(&fixtures[name]);
            assert!(held_through_restart(&mut recovering, &state, now).is_none(), "{name}");
            assert!(!recovering.holding, "{name}");
        }
        assert_eq!(AlertState::from_json(&fixtures["malformed_red"]).active_level.as_deref(), Some("red"));
        let missing = AlertState::from_json(&fixtures["missing"]);
        assert!(held_through_restart(&mut applied, &missing, now + SIGNAL_LOST_WINDOW).is_none());
        assert!(!applied.holding);
    }

    #[test]
    fn shared_fixtures_distinguish_explicit_false_from_missing_and_mistyped_fields() {
        let fixtures = alert_state_fixtures();
        let idle = AlertState::from_json(&fixtures["idle"]);
        let sock_off = AlertState::from_json(&fixtures["sock_off"]);
        assert_eq!(idle.collecting, Some(false));
        assert_eq!(sock_off.devices()[0].stale, Some(false));
        assert_eq!(sock_off.devices()[0].sock_reporting, Some(false));
        assert_eq!(sock_off.devices()[0].charging, Some(false));

        for name in ["missing", "mistyped"] {
            let state = AlertState::from_json(&fixtures[name]);
            assert_eq!(state.collecting, None, "{name}");
            assert_eq!(state.devices()[0].stale, None, "{name}");
            assert_eq!(state.devices()[0].sock_reporting, None, "{name}");
            assert_eq!(state.devices()[0].charging, None, "{name}");
        }
        let malformed = AlertState::from_json(&fixtures["malformed_device_entries"]);
        assert_eq!(malformed.devices().len(), 4);
        assert_eq!(malformed.devices()[3].device_serial.as_deref(), Some("A1"));
        for payload in [Value::Null, json!(3), json!("text"), json!([{"collecting": false}])] {
            let state = AlertState::from_json(&payload);
            assert_eq!(state.collecting, None);
            assert!(state.devices.is_none());
        }
    }

    #[test]
    fn restarted_server_without_devices_does_not_clear_held_red() {
        let now = Instant::now();
        let mut applied = held_red(now);
        let starting = AlertState::from_json(&json!({
            "level": "none", "active_level": "none", "collector_status": "starting", "devices": [],
        }));
        let held = held_through_restart(&mut applied, &starting, now + Duration::from_secs(4)).expect("held");
        assert_eq!(held["level"], "red");
        assert_eq!(held["active_level"], "red");
        assert_eq!(held["signal_lost"], true);
        assert!(applied.holding);

        // Collector ok but the sock is still stale: keep holding.
        let stale = AlertState::from_json(&json!({
            "level": "none", "collector_status": "ok", "devices": [{ "stale": true, "level": "none" }],
        }));
        assert!(held_through_restart(&mut applied, &stale, now + Duration::from_secs(8)).is_some());
        // needs_signin / retrying with devices also hold.
        for status in ["retrying", "needs_signin"] {
            let s = AlertState::from_json(&json!({ "level": "none", "collector_status": status, "devices": [{ "stale": true }] }));
            assert!(held_through_restart(&mut held_red(now), &s, now).is_some());
        }
        // Bounded by the signal-lost window since the last real answer.
        let late = held_through_restart(&mut applied, &starting, now + SIGNAL_LOST_WINDOW);
        assert!(late.is_none() && !applied.holding);
    }

    #[test]
    fn fresh_device_or_server_alert_releases_the_hold() {
        let now = Instant::now();
        let mut applied = held_red(now);
        let starting = AlertState::from_json(&json!({ "level": "none", "collector_status": "starting", "devices": [] }));
        assert!(held_through_restart(&mut applied, &starting, now).is_some());
        let fresh = AlertState::from_json(&json!({
            "level": "none", "collector_status": "ok", "devices": [{ "stale": false, "level": "none" }],
        }));
        assert!(held_through_restart(&mut applied, &fresh, now).is_none());
        assert!(!applied.holding);

        let red = AlertState::from_json(&json!({ "level": "red", "collector_status": "starting", "devices": [] }));
        assert!(held_through_restart(&mut held_red(now), &red, now).is_none());
        // A normal answer with stale devices and a healthy collector (the
        // server's own signal-lost expiry) is not a restart: not held.
        let expired = AlertState::from_json(&json!({ "level": "none", "collector_status": "ok", "devices": [{ "stale": true }] }));
        assert!(held_through_restart(&mut held_red(now), &expired, now).is_none());
        // Nothing held: nothing to keep.
        let mut quiet = held_red(now);
        quiet.level = "none".into();
        assert!(held_through_restart(&mut quiet, &starting, now).is_none());
    }
}
