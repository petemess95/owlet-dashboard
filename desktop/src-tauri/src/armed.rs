//! "Armed" verdict (will this PC sound an alert right now?), keep-awake and
//! the sidecar watchdog decision. The decisions are pure functions over plain
//! inputs so they are unit-tested without Windows; the alert thread gathers
//! the facts and applies the results.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::alert_loop::{AlertState, DeviceAlertState};
use crate::audio::{select_devices, AudioStatus, EndpointFacts};

/// Polls before the server counts as unreachable (alert_loop's limit).
pub(crate) const UNREACHABLE_AFTER: u32 = 3;

// ---------------------------------------------------------------------------
// Verdict
// ---------------------------------------------------------------------------

pub(crate) struct VerdictInputs<'a> {
    /// Last /api/alert-state; `None` while the server is unreachable.
    pub(crate) state: Option<&'a AlertState>,
    pub(crate) failures: u32,
    /// Endpoint presence/mute, or the error from querying them.
    pub(crate) endpoints: &'a Result<EndpointFacts, String>,
    pub(crate) audio: &'a AudioStatus,
    pub(crate) alarm_device: &'a str,
    pub(crate) unmute_on_red: bool,
    /// Collecting now, or last known while the server is unreachable.
    pub(crate) collecting: bool,
    pub(crate) keep_awake_held: bool,
    pub(crate) watchdog_capped: bool,
}

/// Fault order; `not_collecting` (informational) always last.
const ORDER: [&str; 10] = ["server", "collector", "watchdog", "no_audio", "muted", "sleep", "stale", "recording", "slow_poll", "not_collecting"];

fn problem(code: &str, text: impl Into<String>) -> Value {
    json!({ "code": code, "text": text.into() })
}

/// Shown before the first poll has finished.
pub(crate) fn pending_verdict() -> Value {
    json!({ "armed": false, "problems": [problem("server", "Checking alert status")] })
}

pub(crate) fn verdict(i: &VerdictInputs) -> Value {
    let mut problems: Vec<Value> = Vec::new();
    let unreachable = i.failures >= UNREACHABLE_AFTER;
    if unreachable {
        problems.push(problem("server", "Dashboard server not responding"));
        if i.watchdog_capped {
            problems.push(problem("watchdog", "Dashboard server keeps stopping"));
        }
    }
    if let (false, Some(state)) = (unreachable, i.state) {
        server_checks(state, &mut problems);
    }
    audio_checks(i, &mut problems);
    if i.collecting && !i.keep_awake_held {
        problems.push(problem("sleep", "PC may sleep"));
    }
    problems.sort_by_key(|p| ORDER.iter().position(|c| p["code"] == *c).unwrap_or(ORDER.len()));
    json!({ "armed": problems.is_empty(), "problems": problems })
}

fn server_checks(state: &AlertState, problems: &mut Vec<Value>) {
    if state.collecting == Some(false) {
        problems.push(problem("not_collecting", "No Owlet account linked"));
    }
    let mut collector_fault = false;
    match state.collector_status.as_deref() {
        Some("needs_signin") => {
            problems.push(problem("collector", "Owlet sign-in needed"));
            collector_fault = true;
        }
        Some("retrying") => {
            problems.push(problem("collector", "Can't reach Owlet, retrying"));
            collector_fault = true;
        }
        Some("starting") => {
            problems.push(problem("collector", "Connecting to Owlet"));
            collector_fault = true;
        }
        _ => {}
    }
    let devices: Vec<_> = state.real_devices().collect();
    if state.collecting == Some(true) && devices.is_empty() && !collector_fault {
        problems.push(problem("collector", "Waiting for first reading"));
    }
    if state.recording_fault == Some(true) {
        problems.push(problem("recording", "Not saving readings"));
    }
    if state.collecting == Some(true) {
        if let Some(secs) = state.poll_interval_seconds.filter(|&s| s > 30) {
            let worst = 2 * secs;
            let delay = if worst >= 120 {
                format!("{}m", (worst + 30) / 60)
            } else {
                format!("{worst}s")
            };
            problems.push(problem("slow_poll", format!("Slow polling (up to {delay} delay)")));
        }
    }
    let multi = devices.len() > 1;
    let name_of = |d: &DeviceAlertState| d.account_name.as_deref().unwrap_or("Sock").to_string();
    for d in &devices {
        let prefix = if multi {
            let name = name_of(d);
            // Two socks on one account share a name; tell them apart by serial.
            let shared = devices.iter().filter(|o| name_of(o) == name).count() > 1;
            match d.device_serial.as_deref() {
                Some(serial) if shared => format!("{name} ({serial}): "),
                _ => format!("{name}: "),
            }
        } else {
            String::new()
        };
        if d.stale == Some(true) {
            let text = match d.age_seconds {
                Some(age) => format!("No data for {}m", ((age / 60.0).floor() as i64).max(1)),
                None => "No recent data".into(),
            };
            problems.push(problem("stale", format!("{prefix}{text}")));
        } else if d.signal_lost == Some(true) {
            problems.push(problem("stale", format!("{prefix}Signal lost")));
        } else if d.sock_reporting == Some(false) {
            let text = if d.charging == Some(true) { "Charging" } else { "Sock off" };
            problems.push(problem("not_collecting", format!("{prefix}{text}")));
        }
    }
}

fn audio_checks(i: &VerdictInputs, problems: &mut Vec<Value>) {
    match i.endpoints {
        Err(_) => problems.push(problem("no_audio", "Can't check the audio device")),
        Ok(facts) => {
            let ids: Vec<String> = facts.endpoints.iter().map(|(id, _)| id.clone()).collect();
            let sel = select_devices(i.alarm_device, &ids, facts.default.as_deref());
            if ids.is_empty() {
                problems.push(problem("no_audio", "No audio device"));
            } else if sel.device_missing {
                problems.push(problem("no_audio", "Chosen audio device not found"));
            } else if sel.ids.is_empty() {
                problems.push(problem("no_audio", "No audio device"));
            } else if !i.unmute_on_red {
                let mutes: Vec<Option<bool>> = sel
                    .ids
                    .iter()
                    .map(|id| facts.endpoints.iter().find(|(e, _)| e == id).and_then(|(_, m)| *m))
                    .collect();
                if mutes.iter().any(|m| m.is_none()) {
                    problems.push(problem("no_audio", "Can't check the audio device"));
                } else if mutes.contains(&Some(true)) {
                    problems.push(problem("muted", "Windows is muted"));
                }
            }
        }
    }
    if i.audio.using_fallback {
        problems.push(problem("no_audio", "Alarm sound fell back to basic playback"));
    }
}

/// First problem that is a fault (anything but `not_collecting`).
pub(crate) fn first_fault(verdict: &Value) -> Option<String> {
    verdict["problems"]
        .as_array()?
        .iter()
        .find(|p| p["code"] != "not_collecting")
        .and_then(|p| p["text"].as_str())
        .map(String::from)
}

// ---------------------------------------------------------------------------
// Keep-awake
// ---------------------------------------------------------------------------

/// Whether to hold ES_SYSTEM_REQUIRED. `collecting` is `None` while the
/// server is unreachable: the last known value is kept, so an outage never
/// releases it on its own.
pub(crate) fn want_keep_awake(setting: bool, collecting: Option<bool>, last_collecting: bool) -> bool {
    setting && collecting.unwrap_or(last_collecting)
}

/// Tracks what we asked Windows for; only calls on changes.
#[derive(Default)]
pub(crate) struct KeepAwake {
    /// What was last applied successfully; `None` forces the next call.
    applied: Option<bool>,
}

impl KeepAwake {
    /// Apply `want` if it changed. Returns whether keep-awake is held.
    /// Must run on the long-lived alert thread: the execution state belongs
    /// to the calling thread, and process exit releases it, which covers
    /// "release on exit".
    pub(crate) fn update(&mut self, want: bool, set: impl FnOnce(bool) -> bool) -> bool {
        if self.applied != Some(want) {
            self.applied = set(want).then_some(want);
        }
        self.applied == Some(true)
    }
}

#[cfg(windows)]
pub(crate) fn set_execution_state(hold: bool) -> bool {
    use windows::Win32::System::Power::{SetThreadExecutionState, ES_CONTINUOUS, ES_SYSTEM_REQUIRED};
    let flags = if hold { ES_CONTINUOUS | ES_SYSTEM_REQUIRED } else { ES_CONTINUOUS };
    let ok = unsafe { SetThreadExecutionState(flags) }.0 != 0;
    crate::log_line(&format!("keep-awake {}: {}", if hold { "hold" } else { "release" }, if ok { "ok" } else { "FAILED" }));
    ok
}

#[cfg(not(windows))]
pub(crate) fn set_execution_state(_hold: bool) -> bool {
    false
}

// ---------------------------------------------------------------------------
// Sidecar watchdog
// ---------------------------------------------------------------------------

pub(crate) const RESTART_SPACING: Duration = Duration::from_secs(65);
pub(crate) const RESTART_WINDOW: Duration = Duration::from_secs(600);
pub(crate) const MAX_RESTARTS: usize = 3;
/// Consecutive poll failures (~30 s) after which a hung sidecar process is
/// treated as wedged and restarted even though the child has not exited.
pub(crate) const HUNG_AFTER: u32 = 15;

#[derive(Debug, PartialEq)]
pub(crate) enum Watch {
    /// Nothing to do (server fine, child still running, or waiting).
    Idle,
    Restart,
    /// Cap reached while the server is still unreachable.
    Capped,
}

/// `child_running`: the sidecar we spawned has not exited (false when we
/// never spawned one). `history`: restart times, oldest first.
pub(crate) fn watchdog_decision(failures: u32, child_running: bool, history: &VecDeque<Instant>, now: Instant) -> Watch {
    if failures < UNREACHABLE_AFTER || (child_running && failures < HUNG_AFTER) {
        return Watch::Idle;
    }
    let recent = history.iter().filter(|t| now.saturating_duration_since(**t) < RESTART_WINDOW).count();
    if recent >= MAX_RESTARTS {
        return Watch::Capped;
    }
    if history.back().is_some_and(|t| now.saturating_duration_since(*t) < RESTART_SPACING) {
        return Watch::Idle;
    }
    Watch::Restart
}

/// Drop restarts older than the rolling window.
pub(crate) fn prune_history(history: &mut VecDeque<Instant>, now: Instant) {
    while history.front().is_some_and(|t| now.saturating_duration_since(*t) >= RESTART_WINDOW) {
        history.pop_front();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ok_audio() -> Result<EndpointFacts, String> {
        Ok(EndpointFacts { endpoints: vec![("spk".into(), Some(false))], default: Some("spk".into()) })
    }

    struct Case {
        state: Option<AlertState>,
        failures: u32,
        endpoints: Result<EndpointFacts, String>,
        audio: AudioStatus,
        alarm_device: String,
        unmute_on_red: bool,
        collecting: bool,
        held: bool,
        capped: bool,
    }

    impl Case {
        fn new(state: Value) -> Self {
            Case {
                state: Some(AlertState::from_json(&state)),
                failures: 0,
                endpoints: ok_audio(),
                audio: AudioStatus::default(),
                alarm_device: "default".into(),
                unmute_on_red: true,
                collecting: true,
                held: true,
                capped: false,
            }
        }
        fn run(&self) -> Value {
            verdict(&VerdictInputs {
                state: self.state.as_ref(),
                failures: self.failures,
                endpoints: &self.endpoints,
                audio: &self.audio,
                alarm_device: &self.alarm_device,
                unmute_on_red: self.unmute_on_red,
                collecting: self.collecting,
                keep_awake_held: self.held,
                watchdog_capped: self.capped,
            })
        }
    }

    fn codes(v: &Value) -> Vec<String> {
        v["problems"].as_array().unwrap().iter().map(|p| p["code"].as_str().unwrap().to_string()).collect()
    }
    fn texts(v: &Value) -> Vec<String> {
        v["problems"].as_array().unwrap().iter().map(|p| p["text"].as_str().unwrap().to_string()).collect()
    }

    fn healthy() -> Value {
        json!({ "collecting": true, "devices": [{ "device_serial": "A1", "account_name": "Baby", "sock_reporting": true }] })
    }

    #[test]
    fn disconnect_warning_preserves_the_underlying_armed_verdict() {
        let fixtures = crate::alert_loop::alert_state_fixtures();
        let warning = fixtures["disconnected"].clone();
        let mut offline = warning.clone();
        offline["disconnected"] = json!(false);
        offline["active_level"] = json!("none");
        offline["level"] = json!("none");
        offline["devices"][0]["disconnected"] = json!(false);
        offline["devices"][0]["level"] = json!("none");
        assert_eq!(Case::new(warning).run(), Case::new(offline).run());
    }

    #[test]
    fn shared_fixtures_preserve_armed_verdicts() {
        let fixtures = crate::alert_loop::alert_state_fixtures();
        for (name, expected_codes, expected_texts) in [
            ("idle", &["not_collecting"][..], &["No Owlet account linked"][..]),
            ("starting", &["collector"], &["Connecting to Owlet"]),
            ("sock_off", &["not_collecting"], &["Sock off"]),
            ("malformed_devices", &["collector"], &["Waiting for first reading"]),
            ("fresh", &[], &[]),
            ("red", &[], &[]),
            ("missing", &[], &[]),
            ("mistyped", &[], &[]),
            ("unknown", &[], &[]),
            ("malformed_device_entries", &[], &[]),
            ("malformed_red", &[], &[]),
        ] {
            let mut case = Case::new(fixtures[name].clone());
            case.collecting = case.state.as_ref().unwrap().collecting == Some(true);
            let result = case.run();
            assert_eq!(result["armed"], expected_codes.is_empty(), "{name}");
            assert_eq!(codes(&result), expected_codes, "{name}");
            assert_eq!(texts(&result), expected_texts, "{name}");
        }
    }

    #[test]
    fn pending_default_is_not_armed() {
        let v = pending_verdict();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["server"]);
        assert_eq!(texts(&v), ["Checking alert status"]);
    }

    #[test]
    fn armed_only_with_no_problems() {
        let v = Case::new(healthy()).run();
        assert_eq!(v, json!({ "armed": true, "problems": [] }));
        let mut c = Case::new(json!({ "collecting": true, "devices": [{ "sock_reporting": false }] }));
        c.collecting = true;
        let v = c.run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["not_collecting"]);
        assert_eq!(texts(&v), ["Sock off"]);
    }

    #[test]
    fn collector_needing_signin_is_a_fault_without_devices() {
        let v = Case::new(json!({ "collecting": true, "collector_status": "needs_signin", "devices": [] })).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["collector"]);
        assert_eq!(texts(&v), ["Owlet sign-in needed"]);
        assert_eq!(first_fault(&v).as_deref(), Some("Owlet sign-in needed"));
    }

    #[test]
    fn retrying_collector_is_a_fault_without_devices() {
        let v = Case::new(json!({ "collecting": true, "collector_status": "retrying", "devices": [] })).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["collector"]);
        assert_eq!(texts(&v), ["Can't reach Owlet, retrying"]);
        assert_eq!(first_fault(&v).as_deref(), Some("Can't reach Owlet, retrying"));
    }

    #[test]
    fn healthy_or_missing_collector_status_adds_no_fault() {
        for status in [Some("ok"), None] {
            let mut state = healthy();
            if let Some(status) = status {
                state["collector_status"] = json!(status);
            }
            let v = Case::new(state).run();
            assert_eq!(v, json!({ "armed": true, "problems": [] }));
            assert_eq!(first_fault(&v), None);
        }
    }

    #[test]
    fn starting_collector_or_empty_devices_is_not_armed() {
        let v = Case::new(json!({ "collecting": true, "collector_status": "starting", "devices": [] })).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["collector"]);
        assert_eq!(texts(&v), ["Connecting to Owlet"]);

        let v = Case::new(json!({ "collecting": true, "collector_status": "ok", "devices": [] })).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["collector"]);
        assert_eq!(texts(&v), ["Waiting for first reading"]);

        let v = Case::new(json!({
            "collecting": true,
            "collector_status": "ok",
            "devices": [{ "device_serial": "TEST", "sock_reporting": true }]
        })).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["collector"]);
    }

    #[test]
    fn signal_lost_without_stale_is_reported_as_fault_not_sock_off() {
        let v = Case::new(json!({
            "collecting": true,
            "devices": [{ "device_serial": "A1", "sock_reporting": false, "signal_lost": true, "stale": false }]
        })).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["stale"]);
        assert_eq!(texts(&v), ["Signal lost"]);
    }

    #[test]
    fn recording_fault_is_reported_and_ordered_after_stale_before_not_collecting() {
        let v = Case::new(json!({
            "collecting": true,
            "recording_fault": true,
            "devices": [
                { "device_serial": "A", "account_name": "Ann", "stale": true, "age_seconds": 120 },
                { "device_serial": "B", "account_name": "Bob", "sock_reporting": false }
            ]
        })).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["stale", "recording", "not_collecting"]);
        assert_eq!(texts(&v), ["Ann: No data for 2m", "Not saving readings", "Bob: Sock off"]);

        let only_rec = Case::new(json!({
            "collecting": true,
            "recording_fault": true,
            "devices": [{ "device_serial": "A1", "account_name": "Baby", "sock_reporting": true }]
        })).run();
        assert_eq!(only_rec["armed"], false);
        assert_eq!(codes(&only_rec), ["recording"]);
        assert_eq!(first_fault(&only_rec).as_deref(), Some("Not saving readings"));
    }

    #[test]
    fn slow_poll_is_reported_above_30_seconds_when_collecting() {
        for interval in [None, Some(5), Some(10), Some(30)] {
            let mut state = healthy();
            if let Some(secs) = interval {
                state["poll_interval_seconds"] = json!(secs);
            }
            assert_eq!(Case::new(state).run()["armed"], true);
        }

        let v60 = Case::new(json!({
            "collecting": true,
            "recording_fault": true,
            "poll_interval_seconds": 60,
            "devices": [
                { "device_serial": "A", "account_name": "Ann", "sock_reporting": true },
                { "device_serial": "B", "account_name": "Bob", "sock_reporting": false }
            ]
        })).run();
        assert_eq!(v60["armed"], false);
        assert_eq!(codes(&v60), ["recording", "slow_poll", "not_collecting"]);
        assert_eq!(texts(&v60), ["Not saving readings", "Slow polling (up to 2m delay)", "Bob: Sock off"]);

        let v300 = Case::new(json!({
            "collecting": true,
            "poll_interval_seconds": 300,
            "devices": [{ "device_serial": "A1", "sock_reporting": true }]
        })).run();
        assert_eq!(v300["armed"], false);
        assert_eq!(codes(&v300), ["slow_poll"]);
        assert_eq!(texts(&v300), ["Slow polling (up to 10m delay)"]);

        let idle = Case::new(json!({
            "collecting": false,
            "poll_interval_seconds": 300,
            "devices": []
        })).run();
        assert_eq!(codes(&idle), ["not_collecting"]);
    }

    #[test]
    fn collector_fault_precedes_local_and_stale_faults() {
        let mut c = Case::new(json!({ "collecting": true, "collector_status": "retrying", "devices": [
            { "device_serial": "A", "stale": true },
            { "device_serial": "B", "sock_reporting": false },
        ]}));
        c.endpoints = Ok(EndpointFacts::default());
        let v = c.run();
        assert_eq!(codes(&v), ["collector", "no_audio", "stale", "not_collecting"]);
        assert_eq!(first_fault(&v).as_deref(), Some("Can't reach Owlet, retrying"));
    }

    #[test]
    fn unreachable_server_skips_server_checks_but_runs_local_ones() {
        let mut c = Case::new(json!({ "collecting": false, "devices": [{ "stale": true }] }));
        c.failures = 3;
        c.state = None;
        c.held = false;
        c.endpoints = Ok(EndpointFacts::default());
        let v = c.run();
        assert_eq!(codes(&v), ["server", "no_audio", "sleep"]);
        assert_eq!(texts(&v)[0], "Dashboard server not responding");
        // Two failures are not yet "unreachable".
        let mut c = Case::new(healthy());
        c.failures = 2;
        assert_eq!(c.run()["armed"], true);
    }

    #[test]
    fn watchdog_reported_only_when_capped_and_unreachable() {
        let mut c = Case::new(healthy());
        c.capped = true;
        assert_eq!(c.run()["armed"], true);
        c.failures = 3;
        c.state = None;
        let v = c.run();
        assert_eq!(codes(&v), ["server", "watchdog"]);
        assert_eq!(texts(&v)[1], "Dashboard server keeps stopping");
    }

    #[test]
    fn not_collecting_texts() {
        let v = Case::new(json!({ "collecting": false, "devices": [] })).run();
        assert_eq!(codes(&v), ["not_collecting"]);
        assert_eq!(texts(&v), ["No Owlet account linked"]);
        let v = Case::new(json!({ "collecting": true, "devices": [{ "sock_reporting": false, "charging": true }] })).run();
        assert_eq!(texts(&v), ["Charging"]);
    }

    #[test]
    fn stale_texts() {
        let dev = |age: Value| json!({ "collecting": true, "devices": [{ "stale": true, "age_seconds": age }] });
        assert_eq!(texts(&Case::new(dev(json!(30))).run()), ["No data for 1m"]);
        assert_eq!(texts(&Case::new(dev(json!(359))).run()), ["No data for 5m"]);
        assert_eq!(texts(&Case::new(dev(Value::Null)).run()), ["No recent data"]);
        assert_eq!(codes(&Case::new(dev(json!(600))).run()), ["stale"]);
    }

    #[test]
    fn multi_device_prefix_and_test_device_ignored() {
        let state = json!({ "collecting": true, "devices": [
            { "device_serial": "A", "account_name": "Ann", "stale": true, "age_seconds": 120 },
            { "device_serial": "B", "account_name": "Bob", "sock_reporting": false },
            { "device_serial": "TEST", "account_name": "Test", "stale": true },
        ]});
        assert_eq!(texts(&Case::new(state).run()), ["Ann: No data for 2m", "Bob: Sock off"]);
        // One real device plus TEST: no prefix, TEST ignored.
        let state = json!({ "collecting": true, "devices": [
            { "device_serial": "A", "account_name": "Ann", "stale": true, "age_seconds": 120 },
            { "device_serial": "TEST", "account_name": "Test", "sock_reporting": false },
        ]});
        assert_eq!(texts(&Case::new(state).run()), ["No data for 2m"]);
    }

    #[test]
    fn never_seen_second_sock_is_not_armed_and_named_by_serial() {
        // The server registers every discovered sock; one that has never read
        // arrives as stale with no age.
        let state = json!({ "collecting": true, "devices": [
            { "device_serial": "A", "account_name": "Baby", "sock_reporting": true, "stale": false },
            { "device_serial": "B", "account_name": "Baby", "sock_reporting": true, "stale": true, "age_seconds": null },
        ]});
        let v = Case::new(state).run();
        assert_eq!(v["armed"], false);
        assert_eq!(codes(&v), ["stale"]);
        assert_eq!(texts(&v), ["Baby (B): No recent data"]);
    }

    #[test]
    fn faults_ordered_before_not_collecting() {
        let mut c = Case::new(json!({ "collecting": false, "devices": [
            { "device_serial": "A", "account_name": "A", "sock_reporting": false },
            { "device_serial": "B", "account_name": "B", "stale": true },
        ]}));
        c.collecting = true;
        c.held = false;
        c.unmute_on_red = false;
        c.endpoints = Ok(EndpointFacts { endpoints: vec![("spk".into(), Some(true))], default: Some("spk".into()) });
        c.audio.using_fallback = true;
        let v = c.run();
        assert_eq!(codes(&v), ["no_audio", "muted", "sleep", "stale", "not_collecting", "not_collecting"]);
        assert_eq!(first_fault(&v).as_deref(), Some("Alarm sound fell back to basic playback"));
    }

    #[test]
    fn audio_device_checks() {
        let mut c = Case::new(healthy());
        c.endpoints = Ok(EndpointFacts::default());
        assert_eq!(texts(&c.run()), ["No audio device"]);
        c.endpoints = ok_audio();
        c.alarm_device = "gone".into();
        assert_eq!(texts(&c.run()), ["Chosen audio device not found"]);
        c.alarm_device = "spk".into();
        assert_eq!(c.run()["armed"], true);
        c.endpoints = Err("boom".into());
        let v = c.run();
        assert_eq!(codes(&v), ["no_audio"]);
        assert_eq!(texts(&v), ["Can't check the audio device"]);
        c.endpoints = ok_audio();
        c.audio.using_fallback = true;
        assert_eq!(texts(&c.run()), ["Alarm sound fell back to basic playback"]);
    }

    #[test]
    fn muted_only_matters_without_unmute_on_red() {
        let mut c = Case::new(healthy());
        c.endpoints = Ok(EndpointFacts {
            endpoints: vec![("spk".into(), Some(true)), ("hp".into(), Some(false))],
            default: Some("spk".into()),
        });
        c.unmute_on_red = true;
        assert_eq!(c.run()["armed"], true);
        c.unmute_on_red = false;
        let v = c.run();
        assert_eq!(codes(&v), ["muted"]);
        assert_eq!(texts(&v), ["Windows is muted"]);
        // Chosen device not muted -> fine; "all" -> any muted counts.
        c.alarm_device = "hp".into();
        assert_eq!(c.run()["armed"], true);
        c.alarm_device = "all".into();
        assert_eq!(codes(&c.run()), ["muted"]);
        // Unknown mute state fails towards "not armed".
        c.endpoints = Ok(EndpointFacts { endpoints: vec![("spk".into(), None)], default: Some("spk".into()) });
        c.alarm_device = "default".into();
        assert_eq!(texts(&c.run()), ["Can't check the audio device"]);
    }

    #[test]
    fn sleep_when_collecting_without_keep_awake() {
        let mut c = Case::new(healthy());
        c.held = false;
        let v = c.run();
        assert_eq!(codes(&v), ["sleep"]);
        assert_eq!(texts(&v), ["PC may sleep"]);
        c.collecting = false;
        assert_eq!(c.run()["armed"], true);
    }

    #[test]
    fn keep_awake_decision() {
        assert!(want_keep_awake(true, Some(true), false));
        assert!(!want_keep_awake(true, Some(false), true));
        assert!(!want_keep_awake(false, Some(true), true));
        // Unreachable server keeps the last known decision.
        assert!(want_keep_awake(true, None, true));
        assert!(!want_keep_awake(true, None, false));
        assert!(!want_keep_awake(false, None, true));
    }

    #[test]
    fn keep_awake_calls_only_on_change_and_retries_failures() {
        let mut ka = KeepAwake::default();
        let mut calls = Vec::new();
        assert!(ka.update(true, |w| { calls.push(w); true }));
        assert!(ka.update(true, |w| { calls.push(w); true }));
        assert!(!ka.update(false, |w| { calls.push(w); true }));
        assert_eq!(calls, [true, false]);
        // A failed hold is not held and is retried next poll.
        assert!(!ka.update(true, |_| false));
        let mut retried = false;
        assert!(ka.update(true, |_| { retried = true; true }));
        assert!(retried);
    }

    #[test]
    fn watchdog_waits_for_three_failures_and_a_dead_child() {
        let now = Instant::now();
        let h = VecDeque::new();
        assert_eq!(watchdog_decision(2, false, &h, now), Watch::Idle);
        assert_eq!(watchdog_decision(3, true, &h, now), Watch::Idle);
        assert_eq!(watchdog_decision(3, false, &h, now), Watch::Restart);
        assert_eq!(watchdog_decision(HUNG_AFTER - 1, true, &h, now), Watch::Idle);
        assert_eq!(watchdog_decision(HUNG_AFTER, true, &h, now), Watch::Restart);
    }

    #[test]
    fn watchdog_spacing_cap_and_rolling_recovery() {
        let t0 = Instant::now();
        let mut h = VecDeque::from([t0]);
        assert_eq!(watchdog_decision(5, false, &h, t0 + RESTART_SPACING - Duration::from_secs(1)), Watch::Idle);
        assert_eq!(watchdog_decision(5, false, &h, t0 + RESTART_SPACING), Watch::Restart);
        h.push_back(t0 + Duration::from_secs(60));
        h.push_back(t0 + Duration::from_secs(120));
        let t = t0 + Duration::from_secs(300);
        assert_eq!(watchdog_decision(5, false, &h, t), Watch::Capped);
        // Server back: no Capped report.
        assert_eq!(watchdog_decision(0, false, &h, t), Watch::Idle);
        // Oldest restart leaves the window -> restarts possible again.
        let t = t0 + RESTART_WINDOW;
        assert_eq!(watchdog_decision(5, false, &h, t), Watch::Restart);
        prune_history(&mut h, t);
        assert_eq!(h.len(), 2);
    }
}
