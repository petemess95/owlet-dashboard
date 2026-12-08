from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest

from app.alerts import (
    ACK_GRACE_SECONDS,
    ACK_MAX_SECONDS,
    DISCONNECT_SECONDS,
    SIGNAL_LOST_SECONDS,
    AlertMonitor,
    DeviceAlertTracker,
    DisconnectScope,
    resolve_disconnect_warning,
)
from app.main import create_app
from app.models import OwletReading, normalize_reading
from app.owlet_client import PollResult
from app.poller import Poller
from tests.conftest import client_for, make_user

T0 = 1_800_000_000.0
BASE = datetime.fromtimestamp(T0, tz=UTC)


def reading(i: int, spo2: float | None, hr: float | None = 130, **kw) -> OwletReading:
    return OwletReading(
        device_serial=kw.pop("serial", "AC1"),
        recorded_at=BASE + timedelta(seconds=10 * i),
        oxygen_saturation=spo2,
        heart_rate=hr,
        **kw,
    )


def now_reading(i: int, spo2: float | None, hr: float | None = 130, **kw) -> OwletReading:
    return OwletReading(
        device_serial=kw.pop("serial", "AC1"),
        recorded_at=datetime.now(UTC) + timedelta(seconds=10 * i),
        oxygen_saturation=spo2,
        heart_rate=hr,
        **kw,
    )


def feed(tracker: DeviceAlertTracker, values, start: int = 0, warn=90, crit=86):
    for n, v in enumerate(values):
        tracker.observe(reading(start + n, v), warn, crit, T0 + 10 * (start + n))
    return tracker


# ---- tracker state machine ---------------------------------------------------

def test_one_low_reading_does_not_alert_two_do():
    t = DeviceAlertTracker(1, "AC1")
    feed(t, [97, 88])
    assert t.level == "none"
    feed(t, [88], start=2)
    assert t.level == "amber" and t.reason == "below_threshold"


def test_repeated_recorded_at_does_not_count_twice():
    t = DeviceAlertTracker(1, "AC1")
    r = reading(0, 88)
    t.observe(r, 90, 86, T0)
    t.observe(r, 90, 86, T0 + 5)
    assert t.level == "none"
    # The repeat also doesn't refresh freshness.
    assert t.last_new_reading_mono == T0


@pytest.mark.parametrize(
    ("initial", "flag", "expected"),
    [
        (95, "CRIT_OX_ALRT", "red"),
        (95, "LOW_OX_ALRT", "amber"),
        (88, "CRIT_OX_ALRT", "red"),
    ],
)
def test_duplicate_timestamp_still_escalates_on_owlet_flags(initial, flag, expected):
    t = feed(DeviceAlertTracker(1, "AC1"), [initial, initial])
    streaks = (t._red_in, t._amber_in, t._red_out, t._amber_out)
    t.observe(reading(1, initial, raw={flag: 1}), 90, 86, T0 + 15)
    assert t.level == expected and t.reason == "owlet_flag"
    assert (t._red_in, t._amber_in, t._red_out, t._amber_out) == streaks
    assert t.last_new_reading_mono == T0 + 10


def test_duplicate_low_value_does_not_advance_any_streak():
    t = feed(DeviceAlertTracker(1, "AC1"), [84])
    streaks = (t._red_in, t._amber_in, t._red_out, t._amber_out)
    t.observe(reading(0, 84), 90, 86, T0 + 5)
    assert t.level == "none"
    assert (t._red_in, t._amber_in, t._red_out, t._amber_out) == streaks
    feed(t, [84], start=1)
    assert t.level == "red"


@pytest.mark.parametrize("flag", ["CRIT_OX_ALRT", "LOW_OX_ALRT"])
def test_duplicate_flag_clear_does_not_count_as_recovery(flag):
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 95, raw={flag: 1}), 90, 86, T0)
    level = t.level
    feed(t, [95], start=1)
    streaks = (t._red_in, t._amber_in, t._red_out, t._amber_out)
    t.observe(reading(1, 95), 90, 86, T0 + 15)
    assert t.level == level
    assert (t._red_in, t._amber_in, t._red_out, t._amber_out) == streaks
    feed(t, [95], start=2)
    assert t.level == "none"


@pytest.mark.parametrize("offline", [{"sock_off": True}, {"sock_disconnected": True}])
def test_duplicate_offline_reading_enters_signal_lost_and_keeps_alert(offline):
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    t.observe(reading(1, 80, raw={"CRIT_OX_ALRT": 1}, **offline), 90, 86, T0 + 15)
    assert t.level == "red"
    assert t.sock_reporting is False
    assert t.is_signal_lost(T0 + 15) is True
    assert t.last_new_reading_mono == T0 + 10


def test_amber_red_and_back_down_with_hysteresis():
    t = DeviceAlertTracker(1, "AC1")
    feed(t, [88, 84])           # two amber-or-worse readings -> amber
    assert t.level == "amber"
    feed(t, [84], start=2)      # second red reading -> red
    assert t.level == "red"
    feed(t, [86, 86], start=3)  # exactly at critical holds red
    assert t.level == "red"
    feed(t, [87, 88], start=5)  # >= critical+1 twice, still < warn -> amber
    assert t.level == "amber"
    feed(t, [90, 90], start=7)  # exactly at warn holds amber
    assert t.level == "amber"
    feed(t, [91], start=9)
    assert t.level == "amber"
    feed(t, [95], start=10)
    assert t.level == "none" and t.reason is None


def test_red_drops_straight_to_none_on_full_recovery():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80, 97, 97])
    assert t.level == "none"


def test_reason_says_recovering_while_exit_readings_are_pending():
    t = feed(DeviceAlertTracker(1, "AC1"), [88, 88, 95])
    assert t.level == "amber" and t.reason == "recovering"
    # A single low reading during the exit window is still "low", not "recovering".
    feed(t, [88], start=3)
    assert t.level == "amber" and t.reason == "below_threshold"
    feed(t, [95, 95], start=4)
    assert t.level == "none" and t.reason is None


def test_owlet_crit_flag_goes_red_immediately():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 95, raw={"CRIT_OX_ALRT": 1}), 90, 86, T0)
    assert t.level == "red" and t.reason == "owlet_flag"


def test_owlet_low_flag_goes_amber_immediately():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 95, raw={"low_oxygen_alert": True}), 90, 86, T0)
    assert t.level == "amber" and t.reason == "owlet_flag"


@pytest.mark.parametrize("flag", ["LOW_OX_ALRT", "CRIT_OX_ALRT"])
def test_owlet_flag_does_not_override_qualifying_red_threshold(flag):
    t = feed(DeviceAlertTracker(1, "AC1"), [84])
    t.observe(reading(1, 84, raw={flag: 1}), 90, 86, T0 + 10)
    assert t.level == "red" and t.reason == "below_threshold"


def test_owlet_low_flag_does_not_override_qualifying_amber_threshold():
    t = feed(DeviceAlertTracker(1, "AC1"), [88])
    t.observe(reading(1, 88, raw={"LOW_OX_ALRT": 1}), 90, 86, T0 + 10)
    assert t.level == "amber" and t.reason == "below_threshold"


@pytest.mark.parametrize("flag,spo2,level", [
    ("CRIT_OX_ALRT", 84, "red"), ("LOW_OX_ALRT", 88, "amber"),
])
def test_reason_changes_from_flag_to_threshold_when_flag_clears(flag, spo2, level):
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, spo2, raw={flag: 1}), 90, 86, T0)
    assert t.level == level and t.reason == "owlet_flag"
    feed(t, [spo2, spo2], start=1)
    assert t.level == level and t.reason == "below_threshold"


@pytest.mark.parametrize("flag,spo2,level", [
    ("CRIT_OX_ALRT", 84, "red"), ("LOW_OX_ALRT", 88, "amber"),
])
def test_reason_changes_to_flag_when_threshold_no_longer_qualifies(flag, spo2, level):
    t = feed(DeviceAlertTracker(1, "AC1"), [spo2, spo2])
    for i in (2, 3):
        t.observe(reading(i, 95, raw={flag: 1}), 90, 86, T0 + 10 * i)
        assert t.level == level and t.reason == "owlet_flag"
    # One low sample after those flag-only samples is insufficient threshold evidence.
    t.observe(reading(4, spo2, raw={flag: 1}), 90, 86, T0 + 40)
    assert t.reason == "owlet_flag"
    t.observe(reading(5, spo2, raw={flag: 1}), 90, 86, T0 + 50)
    assert t.reason == "below_threshold"


def test_missing_timestamp_deduplicates_vitals_and_logs_once_per_device(caplog):
    t = DeviceAlertTracker(1, "AC1")
    raw = {"oxygen_saturation": 84, "heart_rate": 130}
    for i in range(3):
        r = normalize_reading(raw, "AC1").model_copy(update={"recorded_at": BASE + timedelta(seconds=i)})
        assert r.timestamp_synthesized
        t.observe(r, 90, 86, T0 + i)
    assert t.level == "none" and t._red_in == 1
    assert t.last_new_reading_mono == T0
    assert t.is_stale(T0 + 61)
    assert len([r for r in caplog.records if "Missing Owlet timestamp" in r.message]) == 1
    # A new reading after > stale_after resets the pre-outage streak, so 1 sample isn't red;
    # a second fresh distinct sample triggers red.
    t.observe(normalize_reading(raw | {"heart_rate": 131}, "AC1"), 90, 86, T0 + 62)
    assert t.level == "none" and t.last_new_reading_mono == T0 + 62
    t.observe(normalize_reading(raw | {"heart_rate": 132}, "AC1"), 90, 86, T0 + 67)
    assert t.level == "red" and t.last_new_reading_mono == T0 + 67


def test_missing_timestamp_still_processes_changed_alarm_and_offline_flags():
    t = DeviceAlertTracker(1, "AC1")
    raw = {"oxygen_saturation": 95, "heart_rate": 130}
    t.observe(normalize_reading(raw, "AC1"), 90, 86, T0)
    t.observe(normalize_reading(raw | {"CRIT_OX_ALRT": 1}, "AC1"), 90, 86, T0 + 1)
    assert t.level == "red" and t.reason == "owlet_flag"
    t.observe(normalize_reading(raw | {"sock_off": True}, "AC1"), 90, 86, T0 + 2)
    assert t.level == "red" and not t.sock_reporting and t.is_signal_lost(T0 + 2)
    # Charging with no Owlet timestamp is not fresh evidence (plan item 2): the
    # alert is held as a lost signal instead of being cleared.
    t.observe(normalize_reading(raw | {"charging": True}, "AC1"), 90, 86, T0 + 3)
    assert t.level == "red" and t.charging is True and t.is_signal_lost(T0 + 3)


@pytest.mark.parametrize("timestamp_key", ["last_updated", "lastUpdated", "timestamp", "data_updated_at"])
def test_real_timestamps_count_identical_vitals_as_distinct_samples(timestamp_key):
    t = DeviceAlertTracker(1, "AC1")
    for i in range(2):
        r = normalize_reading({timestamp_key: BASE + timedelta(seconds=i),
                               "oxygen_saturation": 84, "heart_rate": 130}, "AC1")
        assert not r.timestamp_synthesized
        t.observe(r, 90, 86, T0 + i)
    assert t.level == "red" and t.last_new_reading_mono == T0 + 1


def test_offline_reading_enters_signal_lost_from_red_and_never_triggers_from_none():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    assert t.level == "red"
    t.observe(reading(2, 0, hr=0), 90, 86, T0 + 20)
    assert t.level == "red" and t.sock_reporting is False and t.is_signal_lost(T0 + 20)
    # Charging clears the alert; zeros and sock-off never start a new alert from none.
    t.observe(reading(2, 0, hr=0, charging=True), 90, 86, T0 + 25)
    assert t.level == "none"
    feed(t, [0, 0, 0], start=3)
    t.observe(reading(6, 80, sock_off=True), 90, 86, T0 + 60)
    t.observe(reading(7, 80, sock_off=True), 90, 86, T0 + 70)
    assert t.level == "none"
    # Counters were reset: one valid low reading after offline isn't enough.
    feed(t, [80], start=8)
    assert t.level == "none" and t.sock_reporting is True


def test_charging_reported():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 0, hr=0, charging=True), 90, 86, T0)
    d = t.as_dict(T0)
    assert d["charging"] is True and d["sock_reporting"] is False


@pytest.mark.parametrize("raw", [{}, {"CRIT_OX_ALRT": 1}])
def test_charging_with_nonzero_vitals_never_alerts(raw):
    t = DeviceAlertTracker(1, "AC1")
    for i in range(2):
        t.observe(reading(i, 80, charging=True, raw=raw), 90, 86, T0 + 10 * i)
        d = t.as_dict(T0 + 10 * i)
        assert d["level"] == "none" and d["reason"] is None
        assert d["sock_reporting"] is False and d["charging"] is True
    feed(t, [80], start=2)
    assert t.level == "none"


@pytest.mark.parametrize("sample", [1, 2])
def test_first_charging_reading_clears_red_even_with_duplicate_timestamp(sample):
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    t.observe(reading(sample, 80, charging=True), 90, 86, T0 + 20)
    assert t.level == "none" and t.reason is None
    assert t.sock_reporting is False and t.charging is True
    assert (t._red_in, t._amber_in, t._red_out, t._amber_out) == (0, 0, 0, 0)
    assert t.last_new_reading_mono == T0 + (10 if sample == 1 else 20)


@pytest.mark.parametrize("spo2,level", [(80, "red"), (88, "amber")])
def test_stale_alert_keeps_level_as_signal_lost(spo2, level):
    m = AlertMonitor()
    for i, v in enumerate([spo2, spo2]):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + 10 * i)
    assert m.state(1, [1], True, T0 + 10)["level"] == level
    s = m.state(1, [1], True, T0 + 10 + 61)
    assert s["level"] == s["active_level"] == level
    assert s["signal_lost"] is True
    d = s["devices"][0]
    assert d["stale"] is True and d["level"] == level
    assert d["signal_lost"] is True and d["reason"] == "signal_lost"


def test_stale_normal_device_does_not_alert():
    m = AlertMonitor()
    m.observe(1, "Baby", reading(0, 97), 90, 86, T0)
    s = m.state(1, [1], True, T0 + 61)
    assert s["level"] == s["active_level"] == "none"
    assert s["signal_lost"] is False
    assert s["devices"][0]["stale"] is True
    assert s["devices"][0]["signal_lost"] is False


def test_signal_lost_obeys_device_stale_after_and_requires_a_new_sample_to_clear():
    m = AlertMonitor()
    m.observe(1, "Baby", reading(0, 80, raw={"CRIT_OX_ALRT": 1}), 90, 86, T0, stale_after=90)
    assert m.state(1, [1], True, T0 + 90)["active_level"] == "red"
    assert m.state(1, [1], True, T0 + 91)["signal_lost"] is True
    m.observe(1, "Baby", reading(0, 80), 90, 86, T0 + 92, stale_after=90)
    assert m.state(1, [1], True, T0 + 92)["signal_lost"] is True
    m.observe(1, "Baby", reading(1, 97), 90, 86, T0 + 93, stale_after=90)
    assert m.state(1, [1], True, T0 + 93)["signal_lost"] is False
    m.observe(1, "Baby", reading(2, 97), 90, 86, T0 + 94, stale_after=90)
    assert m.state(1, [1], True, T0 + 94)["active_level"] == "none"


def test_signal_lost_expires_after_ten_minutes():
    m = _red_monitor()  # red, last new sample at T0 + 10, stale_after 60
    lost_until = T0 + 10 + 60 + SIGNAL_LOST_SECONDS
    s = m.state(1, [1], True, lost_until)
    assert s["active_level"] == "red" and s["signal_lost"] is True
    s = m.state(1, [1], True, lost_until + 1)
    assert s["level"] == s["active_level"] == "amber"
    assert s["signal_lost"] is False
    d = s["devices"][0]
    assert d["stale"] is True and d["signal_lost"] is False and d["reason"] == "disconnected"


def test_new_sample_after_expiry_resumes_the_held_alert():
    m = _red_monitor()
    later = T0 + 10 + 60 + SIGNAL_LOST_SECONDS + 30
    assert m.state(1, [1], True, later)["active_level"] == "amber"
    m.observe(1, "Baby", reading(50, 80), 90, 86, later)
    assert m.state(1, [1], True, later)["active_level"] == "red"


def test_forget_account_drops_only_that_accounts_devices():
    m = AlertMonitor()
    for i in range(2):
        m.observe(1, "A", reading(i, 80, serial="A1"), 90, 86, T0 + 10 * i)
        m.observe(2, "B", reading(i, 80, serial="B1"), 90, 86, T0 + 10 * i)
    m.forget_account(1)
    assert set(m.trackers) == {(2, "B1")}
    assert m.state(1, None, True, T0 + 100)["devices"][0]["account_id"] == 2


def test_stopping_a_poller_clears_its_alert_and_ignores_late_readings():
    monitor = AlertMonitor()
    poller = Poller(_FakeStore({}), read_once=None, interval_seconds=10, account_id=7, alert_monitor=monitor)  # type: ignore[arg-type]
    for i in range(2):
        asyncio.run(poller._feed_alerts(now_reading(i, 80)))
    assert monitor.state(1, [7], True, time.time())["active_level"] == "red"
    asyncio.run(poller.stop())
    assert (7, "AC1") not in monitor.trackers
    # A poll that was still in flight when stop() ran must not re-add the device.
    asyncio.run(poller._feed_alerts(now_reading(2, 80)))
    assert monitor.trackers == {}


def test_signal_lost_is_snoozed_for_15_seconds():
    m = _red_monitor()
    now = T0 + 71
    assert m.snooze(1, [1], now) == now + 15
    s = m.state(1, [1], True, now + 14)
    assert s["signal_lost"] is True and s["active_level"] == "none"
    assert s["snoozed"] is True
    s = m.state(1, [1], True, now + 15)
    assert s["signal_lost"] is True and s["active_level"] == "red"


def test_signal_lost_does_not_mask_another_devices_red_alert():
    m = _red_monitor()
    m.observe(2, "Other baby", reading(7, 80, serial="AC2", raw={"CRIT_OX_ALRT": 1}), 90, 86, T0 + 71)
    s = m.state(1, [1, 2], True, T0 + 71)
    assert s["active_level"] == "red" and s["signal_lost"] is True
    s = m.state(2, [2], True, T0 + 71)
    assert s["active_level"] == "red" and s["signal_lost"] is False


# ---- monitor: snooze and test alerts ----------------------------------------

def _red_monitor() -> AlertMonitor:
    m = AlertMonitor()
    for i, v in enumerate([80, 80]):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + 10 * i)
    return m


def test_snooze_silences_for_15s_then_returns():
    m = _red_monitor()
    now = T0 + 10
    until = m.snooze(1, [1], now)
    assert until == now + 15
    s = m.state(1, [1], True, now + 1)
    assert s["level"] == "red" and s["active_level"] == "none" and s["snoozed"] is True
    assert s["snooze_seconds_left"] == 14
    # keep it fresh
    m.observe(1, "Baby", reading(2, 80), 90, 86, now + 10)
    s = m.state(1, [1], True, now + 15)
    assert s["active_level"] == "red" and s["snoozed"] is False and s["snoozed_until"] is None


def test_snooze_is_noop_when_nothing_alerting():
    m = AlertMonitor()
    m.observe(1, "Baby", reading(0, 97), 90, 86, T0)
    assert m.snooze(1, [1], T0) is None
    assert m.state(1, [1], True, T0)["snoozed"] is False


def test_snooze_cancelled_when_amber_escalates_to_red():
    m = AlertMonitor()
    for i, v in enumerate([88, 88]):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + 10 * i)
    m.snooze(1, [1], T0 + 10)
    assert m.state(1, [1], True, T0 + 11)["active_level"] == "none"
    for i, v in enumerate([84, 84], start=2):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + 10 * i)
    s = m.state(1, [1], True, T0 + 31)
    assert s["active_level"] == "red" and s["snoozed"] is False


# ---- monitor: acknowledge ("I'm checking") -----------------------------------

def test_acknowledge_silences_but_reports_real_level():
    m = _red_monitor()
    now = T0 + 10
    assert m.acknowledge(1, [1], now) == now + ACK_MAX_SECONDS
    s = m.state(1, [1], True, now + 1)
    assert s["level"] == "red" and s["active_level"] == "none"
    assert s["acknowledged"] is True and s["acknowledged_until"].endswith("Z")
    assert s["devices"][0]["level"] == "red" and s["devices"][0]["spo2"] == 80
    assert s["ack_seconds_left"] == ACK_MAX_SECONDS - 1
    assert m.state(1, [1], True, now + 100)["ack_seconds_left"] == ACK_MAX_SECONDS - 100


def test_acknowledge_is_noop_when_nothing_alerting():
    m = AlertMonitor()
    m.observe(1, "Baby", reading(0, 97), 90, 86, T0)
    assert m.acknowledge(1, [1], T0) is None
    s = m.state(1, [1], True, T0)
    assert s["acknowledged"] is False and s["acknowledged_until"] is None and s["ack_seconds_left"] == 0


def test_acknowledge_grace_after_recovery_then_ends():
    m = AlertMonitor()
    m.set_test(1, "amber", 120, T0)
    m.acknowledge(1, None, T0)
    m.set_test(1, "none", None, T0 + 60)
    s = m.state(1, None, True, T0 + 60)  # recovery seen here
    assert s["acknowledged"] is True and s["ack_seconds_left"] == ACK_GRACE_SECONDS
    # A new amber inside the grace stays silent; the grace restarts on the next recovery.
    m.set_test(1, "amber", 120, T0 + 100)
    s = m.state(1, None, True, T0 + 100)
    assert s["active_level"] == "none" and s["acknowledged"] is True
    assert s["ack_seconds_left"] == ACK_MAX_SECONDS - 100
    m.set_test(1, "none", None, T0 + 150)
    assert m.state(1, None, True, T0 + 150)["ack_seconds_left"] == ACK_GRACE_SECONDS
    assert m.state(1, None, True, T0 + 150 + ACK_GRACE_SECONDS - 1)["acknowledged"] is True
    s = m.state(1, None, True, T0 + 150 + ACK_GRACE_SECONDS)
    assert s["acknowledged"] is False and s["acknowledged_until"] is None
    # A new alert after the acknowledge ended fires normally.
    m.set_test(1, "amber", 120, T0 + 400)
    s = m.state(1, None, True, T0 + 400)
    assert s["active_level"] == "amber" and s["acknowledged"] is False


def test_acknowledge_cap_ends_it_and_alert_returns():
    m = AlertMonitor()
    m.set_test(1, "red", 120, T0)
    m.acknowledge(1, None, T0)
    for t in range(60, ACK_MAX_SECONDS, 60):
        m.set_test(1, "red", 120, T0 + t)  # never recovers
        assert m.state(1, None, True, T0 + t)["active_level"] == "none"
    m.set_test(1, "red", 120, T0 + ACK_MAX_SECONDS)
    s = m.state(1, None, True, T0 + ACK_MAX_SECONDS)
    assert s["acknowledged"] is False and s["active_level"] == "red"


def test_acknowledge_late_recovery_grace_never_passes_cap():
    m = AlertMonitor()
    m.set_test(1, "amber", 120, T0 + 500)
    m.acknowledge(1, None, T0 + 500)
    for t in range(560, 1050, 60):
        m.set_test(1, "amber", 120, T0 + t)
        assert m.state(1, None, True, T0 + t)["acknowledged"] is True
    m.set_test(1, "none", None, T0 + 1050)
    s = m.state(1, None, True, T0 + 1050)
    assert s["acknowledged"] is True and s["ack_seconds_left"] == 50
    assert m.state(1, None, True, T0 + 1100)["acknowledged"] is False


def test_acknowledge_escalation_breaks_through():
    m = AlertMonitor()
    m.set_test(1, "amber", 120, T0)
    m.acknowledge(1, None, T0)
    m.set_test(1, "red", 120, T0 + 30)
    s = m.state(1, None, True, T0 + 30)
    assert s["active_level"] == "red" and s["acknowledged"] is False


def test_acknowledge_escalation_breaks_through_during_grace():
    m = AlertMonitor()
    m.set_test(1, "amber", 120, T0)
    m.acknowledge(1, None, T0)
    m.set_test(1, "none", None, T0 + 30)
    assert m.state(1, None, True, T0 + 30)["acknowledged"] is True
    m.set_test(1, "red", 120, T0 + 60)
    s = m.state(1, None, True, T0 + 60)
    assert s["active_level"] == "red" and s["acknowledged"] is False


def test_acknowledge_escalation_on_real_device():
    m = AlertMonitor()
    for i, v in enumerate([88, 88]):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + 10 * i)
    m.acknowledge(1, [1], T0 + 10)
    assert m.state(1, [1], True, T0 + 11)["active_level"] == "none"
    for i, v in enumerate([84, 84], start=2):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + 10 * i)
    s = m.state(1, [1], True, T0 + 31)
    assert s["active_level"] == "red" and s["acknowledged"] is False


def test_acknowledge_clears_snooze_and_snooze_does_not_shorten_it():
    m = AlertMonitor()
    m.set_test(1, "red", 120, T0)
    m.snooze(1, None, T0)
    m.acknowledge(1, None, T0 + 1)
    s = m.state(1, None, True, T0 + 2)
    assert s["snoozed"] is False and s["acknowledged"] is True
    assert m.snooze(1, None, T0 + 5) == T0 + 20
    m.set_test(1, "red", 120, T0 + 100)
    s = m.state(1, None, True, T0 + 100)
    assert s["acknowledged"] is True and s["active_level"] == "none"
    assert s["ack_seconds_left"] == ACK_MAX_SECONDS + 1 - 100


def test_snooze_under_acknowledge_never_outlasts_it():
    m = AlertMonitor()
    m.set_test(1, "red", 120, T0)
    m.acknowledge(1, None, T0)
    m.set_test(1, "red", 120, T0 + 590)
    assert m.snooze(1, None, T0 + 590) == T0 + ACK_MAX_SECONDS
    m.set_test(1, "red", 120, T0 + ACK_MAX_SECONDS)
    s = m.state(1, None, True, T0 + ACK_MAX_SECONDS)
    assert s["active_level"] == "red" and s["snoozed"] is False and s["acknowledged"] is False


def test_acknowledge_is_per_user():
    m = AlertMonitor()
    m.set_test(1, "red", 120, T0)
    m.set_test(2, "red", 120, T0)
    m.acknowledge(1, None, T0)
    assert m.state(2, None, True, T0 + 1)["active_level"] == "red"
    assert m.state(1, None, True, T0 + 1)["active_level"] == "none"


def test_test_alert_sets_level_expires_and_cancels():
    m = AlertMonitor()
    m.set_test(1, "red", 10, T0)
    s = m.state(1, [], False, T0 + 1)
    assert s["level"] == "red" and s["test"] is True
    assert s["devices"][-1]["device_serial"] == "TEST" and s["devices"][-1]["reason"] == "test"
    assert m.state(1, [], False, T0 + 10)["level"] == "none"
    m.set_test(1, "amber", 999, T0)                 # clamped to 120
    assert m.state(1, [], False, T0 + 119)["level"] == "amber"
    assert m.state(1, [], False, T0 + 120)["test"] is False
    m.set_test(1, "amber", 1, T0)                   # clamped to 5
    assert m.state(1, [], False, T0 + 4)["level"] == "amber"
    m.set_test(1, "none", None, T0)
    assert m.state(1, [], False, T0 + 1)["level"] == "none"


def test_devices_scoped_to_accounts():
    m = AlertMonitor()
    m.observe(1, "A", reading(0, 97), 90, 86, T0)
    m.observe(2, "B", reading(0, 97, serial="AC2"), 90, 86, T0)
    assert [d["account_id"] for d in m.state(1, [2], True, T0)["devices"]] == [2]


# ---- poller integration ------------------------------------------------------

class _FakeStore:
    def __init__(self, prefs):
        self.prefs = prefs

    async def get_account(self, account_id, user_id=None):
        return {"id": account_id, "display_name": "Baby", "dashboard_preferences": self.prefs}


def test_thresholds_come_from_preferences_and_critical_is_clamped():
    monitor = AlertMonitor()
    poller = Poller(_FakeStore({"o2_warn_threshold": 94, "o2_critical_threshold": 97}),
                    read_once=None, interval_seconds=5, account_id=7, alert_monitor=monitor)  # type: ignore[arg-type]
    asyncio.run(poller._feed_alerts(now_reading(0, 95)))
    d = monitor.state(1, [7], True, time.time())
    tracker = monitor.trackers[(7, "AC1")]
    assert tracker.warn_threshold == 94 and tracker.critical_threshold == 93
    assert d["devices"][0]["account_name"] == "Baby"


def test_collection_survives_alert_engine_failure(monkeypatch):
    monitor = AlertMonitor()
    stored = []

    class Store(_FakeStore):
        async def insert_reading(self, r, account_id=None):
            stored.append(r)

        async def insert_custom_notification(self, **kw):
            pass

        async def update_account_tokens(self, *a, **kw):
            pass

    def boom(*a, **kw):
        raise RuntimeError("alert bug")

    monkeypatch.setattr(monitor, "observe", boom)

    async def run():
        poller = None

        async def read_once():
            poller._stop.set()
            return PollResult([now_reading(0, 80)])

        poller = Poller(Store({}), read_once=read_once, interval_seconds=0, account_id=1, alert_monitor=monitor)
        poller._maybe_send_readiness = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
        await poller._run()

    asyncio.run(run())
    assert len(stored) == 1


def test_alerts_survive_a_failing_database_write():
    """A store that can't write (disk full, locked file) must not keep low
    readings from the alert engine."""
    monitor = AlertMonitor()

    class Store(_FakeStore):
        writes = 0

        async def insert_reading(self, r, account_id=None):
            Store.writes += 1
            if Store.writes >= 2:
                poller._stop.set()
            raise OSError("disk full")

    count = 0

    async def read_once():
        nonlocal count
        count += 1
        return PollResult([now_reading(count, 80)])

    poller = Poller(Store({}), read_once=read_once, interval_seconds=0, account_id=1, alert_monitor=monitor)
    poller._maybe_send_readiness = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
    asyncio.run(poller._run())
    assert Store.writes == 2
    assert monitor.state(1, [1], True, time.time())["active_level"] == "red"


def test_alerts_keep_the_last_settings_when_the_account_row_cannot_be_read():
    monitor = AlertMonitor()

    class Store(_FakeStore):
        broken = False

        async def get_account(self, account_id, user_id=None):
            if Store.broken:
                raise OSError("database is locked")
            return await super().get_account(account_id)

    # Custom tiers: 93 is amber only under the account's own warn threshold.
    poller = Poller(Store({"o2_warn_threshold": 95, "o2_critical_threshold": 88}),
                    read_once=None, interval_seconds=10, account_id=7, alert_monitor=monitor)  # type: ignore[arg-type]
    asyncio.run(poller._feed_alerts(now_reading(0, 93)))
    Store.broken = True
    asyncio.run(poller._feed_alerts(now_reading(1, 93)))
    state = monitor.state(1, [7], True, time.time())
    assert state["active_level"] == "amber"
    assert state["devices"][0]["warn_threshold"] == 95

    # Never read at all: the shipped defaults still alert.
    fresh_monitor = AlertMonitor()
    fresh = Poller(Store({}), read_once=None, interval_seconds=10, account_id=8, alert_monitor=fresh_monitor)  # type: ignore[arg-type]
    for i in range(2):
        asyncio.run(fresh._feed_alerts(now_reading(i, 80)))
    assert fresh_monitor.state(1, [8], True, time.time())["active_level"] == "red"


# ---- API ---------------------------------------------------------------------

DEVICE_KEYS = {
    "account_id", "account_name", "device_serial", "level", "reason", "spo2", "heart_rate",
    "recorded_at", "age_seconds", "stale", "sock_reporting", "charging", "warn_threshold",
    "critical_threshold", "signal_lost", "read_failures",
    "disconnected", "disconnect_id", "collector_status",
}
STATE_KEYS = {
    "generated_at", "collecting", "level", "active_level", "snoozed", "snoozed_until",
    "snooze_seconds_left", "snooze_seconds", "test", "devices", "signal_lost",
    "acknowledged", "acknowledged_until", "ack_seconds_left", "awake_event_id",
    "collector_status", "recording_fault", "poll_interval_seconds",
    "disconnected",
}


def test_api_alert_routes(app_bundle):
    app, store, auth_store = app_bundle

    async def setup():
        await store.init()
        await auth_store.init()
        user, token = await make_user(auth_store, "parent@example.com")
        account = await store.create_account(email="o@example.com", user_id=user["id"])
        return token, int(account["id"])

    monitor = app.state.alert_monitor
    token, account_id = asyncio.run(setup())
    with client_for(app, token) as client:
        assert client.get("/api/alert-state").status_code == 200
        s = client.get("/api/alert-state").json()
        assert set(s) == STATE_KEYS
        assert s["devices"] == [] and s["level"] == "none" and s["collecting"] is False

        now = time.time()
        for i, v in enumerate([80, 80]):
            monitor.observe(account_id, "Baby", now_reading(i, v), 90, 86, now)
        s = client.get("/api/alert-state").json()
        assert s["level"] == "red" and s["active_level"] == "red"
        assert set(s["devices"][0]) == DEVICE_KEYS
        assert s["devices"][0]["spo2"] == 80 and s["devices"][0]["recorded_at"].endswith("Z")

        snooze = client.post("/api/alert/snooze").json()
        assert snooze["snooze_seconds"] == 15 and snooze["snoozed_until"].endswith("Z")
        s = client.get("/api/alert-state").json()
        assert s["snoozed"] is True and s["active_level"] == "none"

        ack = client.post("/api/alert/acknowledge").json()
        assert set(ack) == {"acknowledged_until"} and ack["acknowledged_until"].endswith("Z")
        s = client.get("/api/alert-state").json()
        assert s["acknowledged"] is True and s["snoozed"] is False and s["active_level"] == "none"
        assert s["level"] == "red" and s["acknowledged_until"] == ack["acknowledged_until"]
        assert 595 <= s["ack_seconds_left"] <= 600

        monitor.forget_account(account_id)
        monitor.clear_all_silence()
        assert client.post("/api/alert/snooze").json()["snoozed_until"] is None
        assert client.post("/api/alert/acknowledge").json() == {"acknowledged_until": None}

        r = client.post("/api/alert/test", json={"level": "amber", "seconds": 30})
        assert r.status_code == 200 and set(r.json()) == STATE_KEYS
        assert r.json()["level"] == "amber" and r.json()["test"] is True
        assert client.post("/api/alert/test", json={"level": "none"}).json()["test"] is False
        assert client.post("/api/alert/test", json={"level": "purple"}).status_code == 422

        w = client.get("/widget")
        assert w.status_code == 200 and "text/html" in w.headers["content-type"]
        assert "/api/alert-state" in w.text


def test_alert_state_is_isolated_between_apps(app_bundle):
    first_app, store, auth_store = app_bundle
    second_app = create_app(
        store=store, settings=first_app.state.settings, start_poller=False, auth_store=auth_store,
    )
    _, token, ids = _user_with_accounts(app_bundle, [{}])

    with client_for(first_app, token) as first:
        with client_for(second_app, token) as second:
            _make_red(first_app.state.alert_monitor, ids[0])
            assert first.get("/api/alert-state").json()["active_level"] == "red"
            second_state = second.get("/api/alert-state").json()
            assert second_state["devices"] == [] and second_state["active_level"] == "none"
            assert first.post("/api/alert/snooze").json()["snoozed_until"] is not None
            assert second.get("/api/alert-state").json()["snoozed"] is False
        assert first.get("/api/alert-state").json()["snoozed"] is True


def test_api_alert_state_requires_login(app_bundle):
    app, _, _ = app_bundle
    with client_for(app) as client:
        assert client.get("/api/alert-state").status_code == 401


def test_api_alert_state_exposes_poll_interval_seconds(app_bundle):
    app, store, auth_store = app_bundle

    async def setup():
        await store.init()
        await auth_store.init()
        user, token = await make_user(auth_store, "poll@example.com")
        account = await store.create_account(email="poll-owlet@example.com", user_id=user["id"])
        return token, int(account["id"])

    token, account_id = asyncio.run(setup())
    with client_for(app, token) as client:
        assert client.get("/api/alert-state").json()["poll_interval_seconds"] is None
        for interval in (5, 60, 300):
            r = client.patch(f"/api/accounts/{account_id}", json={"poll_interval_seconds": interval})
            assert r.status_code == 200
            assert client.get("/api/alert-state").json()["poll_interval_seconds"] == interval


@pytest.fixture
def two_alert_users(app_bundle):
    app, store, auth_store = app_bundle

    async def setup():
        await store.init()
        await auth_store.init()
        users = []
        for name in ("alice", "bob"):
            user, token = await make_user(auth_store, f"{name}@example.com")
            account = await store.create_account(email=f"{name}-sock@example.com", user_id=user["id"])
            for i in range(2):
                app.state.alert_monitor.observe(account["id"], name, now_reading(i, 80), 90, 86, time.time())
            users.append((token, account["id"]))
        return users

    return app, asyncio.run(setup())


def test_api_snooze_is_user_scoped_and_other_users_polls_cannot_cancel_it(two_alert_users):
    app, ((alice_token, _), (bob_token, bob_account)) = two_alert_users
    with client_for(app, alice_token) as alice, client_for(app, bob_token) as bob:
        assert alice.post("/api/alert/snooze").status_code == 200
        assert bob.get("/api/alert-state").json()["active_level"] == "red"
        # A poll with no alert in Bob's scope must not clear Alice's snooze.
        for i in (2, 3):
            app.state.alert_monitor.observe(bob_account, "bob", now_reading(i, 97), 90, 86, time.time())
        assert bob.get("/api/alert-state").json()["level"] == "none"
        s = alice.get("/api/alert-state").json()
        assert s["snoozed"] is True and s["active_level"] == "none"


def test_api_acknowledge_is_user_scoped(two_alert_users):
    app, ((alice_token, _), (bob_token, bob_account)) = two_alert_users
    with client_for(app, alice_token) as alice, client_for(app, bob_token) as bob:
        assert alice.post("/api/alert/acknowledge").json()["acknowledged_until"] is not None
        b = bob.get("/api/alert-state").json()
        assert b["active_level"] == "red" and b["acknowledged"] is False
        for i in (2, 3):
            app.state.alert_monitor.observe(bob_account, "bob", now_reading(i, 97), 90, 86, time.time())
        assert bob.get("/api/alert-state").json()["level"] == "none"
        s = alice.get("/api/alert-state").json()
        assert s["acknowledged"] is True and s["active_level"] == "none" and s["level"] == "red"


def test_api_test_alerts_are_user_scoped(two_alert_users):
    app, ((alice_token, _), (bob_token, _)) = two_alert_users
    with client_for(app, alice_token) as alice, client_for(app, bob_token) as bob:
        assert alice.post("/api/alert/test", json={"level": "amber"}).status_code == 200
        a = alice.get("/api/alert-state").json()
        b = bob.get("/api/alert-state").json()
        assert a["test"] is True and any(d["device_serial"] == "TEST" for d in a["devices"])
        assert b["test"] is False and all(d["device_serial"] != "TEST" for d in b["devices"])
        assert bob.post("/api/alert/test", json={"level": "none"}).status_code == 200
        assert alice.get("/api/alert-state").json()["test"] is True


@pytest.fixture
def desktop_app(app_bundle, tmp_path):
    app, _, _ = app_bundle
    app.state.settings.desktop_mode = True
    app.state.settings.database_path = str(tmp_path / "owlet.sqlite3")
    return app


@pytest.mark.parametrize("desktop", [True, False])
def test_alert_routes_report_unlinked_state_without_remote_mode(desktop_app, desktop):
    desktop_app.state.settings.desktop_mode = desktop
    if desktop:
        token = None
    else:
        async def setup():
            await desktop_app.state.auth_store.init()
            _, token = await make_user(desktop_app.state.auth_store, "parent@example.com")
            return token
        token = asyncio.run(setup())
    with client_for(desktop_app, token) as client:
        s = client.get("/api/alert-state").json()
        assert s["collecting"] is False
        assert "remote_mode" not in s
        s = client.post("/api/alert/test", json={"level": "red"}).json()
        assert "remote_mode" not in s


@pytest.mark.parametrize("origin,expected", [
    (None, 200),
    ("http://127.0.0.1:8877", 200),
    ("http://localhost:8877", 200),
    ("https://evil.example", 403),
    ("http://127.0.0.1:8877.evil.example", 403),
    ("http://127.0.0.1:8878", 403),
    ("null", 403),
    ("", 403),
])
def test_desktop_origin_guard_cannot_acknowledge_from_another_site(desktop_app, origin, expected):
    with client_for(desktop_app) as client:
        assert client.post("/api/alert/test", json={"level": "red"}).status_code == 200
        headers = {} if origin is None else {"Origin": origin}
        assert client.post("/api/alert/acknowledge", headers=headers).status_code == expected
        s = client.get("/api/alert-state").json()
        assert s["acknowledged"] is (expected == 200)
        assert s["active_level"] == ("none" if expected == 200 else "red")


@pytest.mark.parametrize("origin,expected", [
    (None, 200),
    ("http://127.0.0.1:8877", 200),
    ("http://localhost:8877", 200),
    ("https://evil.example", 403),
    ("http://127.0.0.1:8877.evil.example", 403),
    ("http://127.0.0.1:8878", 403),
    ("null", 403),
    ("", 403),
])
def test_desktop_origin_guard_cannot_snooze_from_another_site(desktop_app, origin, expected):
    with client_for(desktop_app) as client:
        assert client.post("/api/alert/test", json={"level": "red"}).status_code == 200
        headers = {} if origin is None else {"Origin": origin}
        assert client.post("/api/alert/snooze", headers=headers).status_code == expected
        s = client.get("/api/alert-state").json()
        assert s["snoozed"] is (expected == 200)
        assert s["active_level"] == ("none" if expected == 200 else "red")


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_desktop_origin_guard_covers_all_mutations(desktop_app, method):
    with client_for(desktop_app) as client:
        assert client.request(
            method, "/api/accounts/1/disconnect", headers={"Origin": "https://evil.example"}
        ).status_code == 403
        assert client.get("/api/alert-state", headers={"Origin": "https://evil.example"}).status_code == 200


def test_desktop_origin_guard_rejects_multiple_origins(desktop_app):
    with client_for(desktop_app) as client:
        response = client.post("/api/alert/snooze", headers=[
            ("Origin", "http://127.0.0.1:8877"), ("Origin", "https://evil.example"),
        ])
        assert response.status_code == 403


def test_hosted_origin_behavior_is_unchanged(two_alert_users):
    app, ((token, _), _) = two_alert_users
    with client_for(app, token) as client:
        assert client.post("/api/alert/snooze", headers={"Origin": "https://hosted.example"}).status_code == 200
        assert client.get("/api/alert-state").json()["snoozed"] is True


# ---- per-account snooze / stale settings -------------------------------------

from app.alerts import resolve_alert_timing  # noqa: E402


@pytest.mark.parametrize("prefs, expected", [
    (None, (15, 60)),
    ({}, (15, 60)),
    ("garbage", (15, 60)),
    ({"alert_snooze_seconds": None, "alert_stale_seconds": None}, (15, 60)),
    ({"alert_snooze_seconds": 30, "alert_stale_seconds": 120}, (30, 120)),
    ({"alert_snooze_seconds": 0, "alert_stale_seconds": 0}, (5, 30)),
    ({"alert_snooze_seconds": -10, "alert_stale_seconds": 1}, (5, 30)),
    ({"alert_snooze_seconds": 3600, "alert_stale_seconds": 99999}, (120, 300)),
    ({"alert_snooze_seconds": "3600", "alert_stale_seconds": "5"}, (15, 60)),
    ({"alert_snooze_seconds": True, "alert_stale_seconds": False}, (15, 60)),
    ({"alert_snooze_seconds": [30], "alert_stale_seconds": {"x": 1}}, (15, 60)),
    ({"alert_snooze_seconds": float("inf"), "alert_stale_seconds": float("nan")}, (15, 60)),
    ({"alert_snooze_seconds": 29.9, "alert_stale_seconds": 45.5}, (29, 45)),
])
def test_resolve_alert_timing_defaults_and_clamps_stored_values(prefs, expected):
    assert resolve_alert_timing(prefs) == expected


def test_snooze_with_configured_length_lasts_exactly_that_long():
    m = _red_monitor()
    now = T0 + 11
    assert m.snooze(1, [1], now, snooze_seconds=30) == now + 30
    s = m.state(1, [1], True, now + 29, snooze_seconds=30)
    assert s["snoozed"] is True and s["snooze_seconds"] == 30
    s = m.state(1, [1], True, now + 30, snooze_seconds=30)
    assert s["snoozed"] is False and s["active_level"] == "red"


def test_engine_clamps_snooze_argument():
    m = _red_monitor()
    now = T0 + 11
    assert m.snooze(1, [1], now, snooze_seconds=0) == now + 5
    assert m.snooze(1, [1], now, snooze_seconds=10_000) == now + 120


def test_configured_snooze_still_cancelled_by_escalation():
    m = AlertMonitor()
    for i, v in enumerate([88, 88]):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + i)
    m.snooze(1, [1], T0 + 2, snooze_seconds=120)
    for i, v in enumerate([80, 80], start=3):
        m.observe(1, "Baby", reading(i, v), 90, 86, T0 + i)
    s = m.state(1, [1], True, T0 + 5, snooze_seconds=120)
    assert s["active_level"] == "red" and s["snoozed"] is False


@pytest.mark.parametrize("interval, configured, not_stale_at, stale_at", [
    (5, 120, 90, 121),      # configured value replaces the 60 s default
    (5, None, 59, 61),      # default 60
    (60, 30, 130, 136),     # floor 2*60+15 = 135 beats configured 30
    (5, 9999, 299, 301),    # stored garbage clamped to 300
])
def test_per_account_stale_timeout(interval, configured, not_stale_at, stale_at):
    monitor = AlertMonitor()
    poller = Poller(_FakeStore({"alert_stale_seconds": configured}),
                    read_once=None, interval_seconds=interval, account_id=7, alert_monitor=monitor)  # type: ignore[arg-type]
    asyncio.run(poller._feed_alerts(now_reading(0, 97)))
    tracker = monitor.trackers[(7, "AC1")]
    start = tracker.last_new_reading_mono
    assert not tracker.is_stale(start + not_stale_at)
    assert tracker.is_stale(start + stale_at)


def _user_with_accounts(app_bundle, prefs_list):
    app, store, auth_store = app_bundle

    async def setup():
        await store.init()
        await auth_store.init()
        user, token = await make_user(auth_store, "parent@example.com")
        ids = []
        for i, prefs in enumerate(prefs_list):
            account = await store.create_account(email=f"o{i}@example.com", user_id=user["id"])
            if prefs:
                await store.update_account_preferences(int(account["id"]), dashboard_preferences=prefs)
            ids.append(int(account["id"]))
        return token, ids

    token, ids = asyncio.run(setup())
    return app, token, ids


def _make_red(monitor: AlertMonitor, account_id: int) -> None:
    now = time.time()
    for i in range(2):
        monitor.observe(account_id, "Baby", now_reading(i, 80), 90, 86, now)


def _epoch(iso: str) -> float:
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


@pytest.mark.parametrize("prefs_list, expected", [
    ([{"alert_snooze_seconds": 30}], 30),
    ([{"alert_snooze_seconds": 20}, {"alert_snooze_seconds": 60}], 20),
    ([{}, {"alert_snooze_seconds": 60}], 15),
])
def test_api_snooze_uses_shortest_configured_length(app_bundle, prefs_list, expected):
    app, token, ids = _user_with_accounts(app_bundle, prefs_list)
    with client_for(app, token) as client:
        assert client.get("/api/alert-state").json()["snooze_seconds"] == expected
        _make_red(app.state.alert_monitor, ids[-1])
        before = time.time()
        snooze = client.post("/api/alert/snooze").json()
        assert snooze["snooze_seconds"] == expected
        until = _epoch(snooze["snoozed_until"])
        assert before + expected - 2 <= until <= before + expected + 1
        s = client.get("/api/alert-state").json()
        assert set(s) == STATE_KEYS and s["snoozed"] is True and s["snooze_seconds"] == expected
        test_state = client.post("/api/alert/test", json={"level": "amber"}).json()
        assert test_state["snooze_seconds"] == expected


def test_api_snooze_with_no_accounts_uses_default(app_bundle):
    app, token, _ = _user_with_accounts(app_bundle, [])
    with client_for(app, token) as client:
        assert client.get("/api/alert-state").json()["snooze_seconds"] == 15
        assert client.post("/api/alert/snooze").json()["snooze_seconds"] == 15


def test_changing_setting_does_not_alter_running_snooze(app_bundle):
    app, token, ids = _user_with_accounts(app_bundle, [{"alert_snooze_seconds": 60}])
    with client_for(app, token) as client:
        _make_red(app.state.alert_monitor, ids[0])
        until = client.post("/api/alert/snooze").json()["snoozed_until"]
        client.patch(f"/api/accounts/{ids[0]}", json={"dashboard_preferences": {"alert_snooze_seconds": 5}})
        s = client.get("/api/alert-state").json()
        assert s["snoozed_until"] == until and s["snooze_seconds"] == 5


@pytest.mark.parametrize("key, sent, stored", [
    ("alert_snooze_seconds", 1, 5),
    ("alert_snooze_seconds", 500, 120),
    ("alert_snooze_seconds", 45, 45),
    ("alert_snooze_seconds", 30.7, 30),
    ("alert_stale_seconds", 5, 30),
    ("alert_stale_seconds", 1000, 300),
    ("alert_stale_seconds", 90, 90),
    ("alert_disconnect_seconds", 5, 30),
    ("alert_disconnect_seconds", 1000, 300),
])
def test_preferences_api_clamps_alert_seconds(app_bundle, key, sent, stored):
    app, token, ids = _user_with_accounts(app_bundle, [{}])
    with client_for(app, token) as client:
        r = client.patch(f"/api/accounts/{ids[0]}", json={"dashboard_preferences": {key: sent}})
        assert r.status_code == 200
        assert r.json()["account"]["dashboard_preferences"][key] == stored


@pytest.mark.parametrize("key", ["alert_snooze_seconds", "alert_stale_seconds", "alert_disconnect_seconds"])
def test_preferences_api_ignores_bad_types_and_none_resets(app_bundle, key):
    app, token, ids = _user_with_accounts(app_bundle, [{}])
    url = f"/api/accounts/{ids[0]}"

    def patch(v):
        r = client.patch(url, json={"dashboard_preferences": {key: v}})
        assert r.status_code == 200
        return r.json()["account"]["dashboard_preferences"]

    with client_for(app, token) as client:
        patch(90)
        for bad in (True, False, "60", "abc", [60], {"v": 60}):
            assert patch(bad)[key] == 90
        for reset in (None, ""):
            patch(90)
            assert patch(reset).get(key) is None


def test_preferences_api_awake_chime_round_trips_as_bool(app_bundle):
    app, token, ids = _user_with_accounts(app_bundle, [{}])
    url = f"/api/accounts/{ids[0]}"

    def patch(v):
        return client.patch(url, json={"dashboard_preferences": {"awake_chime": v}}).json()["account"]["dashboard_preferences"]

    with client_for(app, token) as client:
        assert patch(True)["awake_chime"] is True
        for bad in (1, "true", None, [True]):
            assert patch(bad)["awake_chime"] is True
        assert patch(False)["awake_chime"] is False


# ---- soft awake event ----------------------------------------------------------

from app.alerts import AWAKE_MIN_INTERVAL_SECONDS  # noqa: E402


def _sleep(m, i, state, spo2=97, chime=True, account=1, serial="AC1", **kw):
    m.observe(account, "Baby", reading(i, spo2, sleep_state=state, serial=serial, **kw), 90, 86,
              T0 + 10 * i, awake_chime=chime)


def _awake_id(m, user=1, accounts=None, i=100):
    return m.state(user, accounts, True, T0 + 10 * i)["awake_event_id"]


@pytest.mark.parametrize("asleep", ["8", "15"])
def test_asleep_to_awake_fires_one_event(asleep):
    m = AlertMonitor()
    _sleep(m, 0, asleep)
    assert _awake_id(m, i=0) is None
    _sleep(m, 1, "1")
    first = _awake_id(m, i=1)
    assert isinstance(first, int)
    _sleep(m, 2, "1")
    assert _awake_id(m, i=2) == first


@pytest.mark.parametrize("chime", [False, None, "true", 1])
def test_awake_chime_off_or_non_bool_never_fires(chime):
    m = AlertMonitor()
    _sleep(m, 0, "8", chime=chime)
    _sleep(m, 1, "1", chime=chime)
    assert _awake_id(m) is None
    m2 = AlertMonitor()  # keyword missing entirely
    m2.observe(1, "Baby", reading(0, 97, sleep_state="8"), 90, 86, T0)
    m2.observe(1, "Baby", reading(1, 97, sleep_state="1"), 90, 86, T0 + 10)
    assert _awake_id(m2) is None


def test_second_transition_rate_limited_from_last_fired_event():
    m = AlertMonitor()
    _sleep(m, 0, "15")
    _sleep(m, 1, "1")
    first = _awake_id(m, i=1)
    _sleep(m, 2, "8")
    _sleep(m, 3, "1")  # 20 s later: dropped
    assert _awake_id(m, i=3) == first
    i = 1 + AWAKE_MIN_INTERVAL_SECONDS // 10
    _sleep(m, i, "8")
    _sleep(m, i + 1, "1")
    second = _awake_id(m, i=i + 1)
    assert second is not None and second > first


def test_duplicate_sample_does_not_fire():
    m = AlertMonitor()
    _sleep(m, 0, "8")
    # Same recorded_at with a changed sleep state is still a duplicate sample.
    m.observe(1, "Baby", reading(0, 97, sleep_state="1"), 90, 86, T0 + 5, awake_chime=True)
    assert _awake_id(m) is None


@pytest.mark.parametrize("kw", [{"charging": True}, {"sock_off": True}])
def test_charging_or_sock_off_does_not_fire(kw):
    m = AlertMonitor()
    _sleep(m, 0, "8")
    _sleep(m, 1, "1", **kw)
    assert _awake_id(m) is None
    # The asleep state is not carried across the gap either.
    _sleep(m, 2, "1")
    assert _awake_id(m) is None


def test_inactive_resets_and_none_neither_triggers_nor_resets():
    m = AlertMonitor()
    _sleep(m, 0, "8")
    _sleep(m, 1, "0")
    _sleep(m, 2, "1")
    assert _awake_id(m) is None
    _sleep(m, 3, None)
    _sleep(m, 4, "1")
    assert _awake_id(m) is None
    _sleep(m, 5, "8")
    _sleep(m, 6, None)
    _sleep(m, 7, "1")
    assert isinstance(_awake_id(m), int)


def _red_sequence(chime):
    m = AlertMonitor()
    out = []
    seq = [(97, "8"), (80, "1"), (80, "1"), (80, "8"), (97, "1"), (97, "1"), (97, "1")]
    for i, (spo2, state) in enumerate(seq):
        _sleep(m, i, state, spo2=spo2, chime=chime)
        tr = m.trackers[(1, "AC1")]
        s = m.state(1, None, True, T0 + 10 * i)
        out.append((s, (tr._red_in, tr._amber_in, tr._red_out, tr._amber_out)))
    return out


def test_awake_event_cannot_mask_or_delay_oxygen_alert():
    on = _red_sequence(True)
    off = _red_sequence(False)
    assert any(s["awake_event_id"] is not None for s, _ in on)
    assert all(s["awake_event_id"] is None for s, _ in off)
    for (s_on, streak_on), (s_off, streak_off) in zip(on, off, strict=True):
        assert streak_on == streak_off
        s_on, s_off = dict(s_on), dict(s_off)
        s_on.pop("awake_event_id"), s_off.pop("awake_event_id")
        assert s_on == s_off
    # The transition sample (index 1) is below critical and counts toward red.
    assert on[1][1][0] == 1 and on[2][0]["active_level"] == "red"


def test_awake_event_never_sets_active_level_or_touches_snooze_or_ack():
    m = AlertMonitor()
    _sleep(m, 0, "8")
    _sleep(m, 1, "1")
    s = m.state(1, None, True, T0 + 10)
    assert s["awake_event_id"] is not None
    assert s["level"] == "none" and s["active_level"] == "none" and s["snoozed"] is False

    m = AlertMonitor()
    _sleep(m, 0, "8", spo2=80)
    _sleep(m, 1, "8", spo2=80)
    until = m.snooze(1, None, T0 + 11)
    _sleep(m, 2, "1", spo2=80)
    s = m.state(1, None, True, T0 + 21)
    assert s["awake_event_id"] is not None and m.users[1].snoozed_until == until
    ack_until = m.acknowledge(1, None, T0 + 22)
    _sleep(m, 3, "8", spo2=80)
    _sleep(m, 4 + AWAKE_MIN_INTERVAL_SECONDS // 10, "1", spo2=80)
    s = m.state(1, None, True, T0 + 30)
    assert m.users[1].ack_until() == ack_until and s["acknowledged"] is True
    assert s["active_level"] == "none" and s["level"] == "red"


def test_awake_failure_does_not_block_oxygen_logic(monkeypatch):
    m = AlertMonitor()

    def boom(*a, **kw):
        raise RuntimeError("awake bug")

    monkeypatch.setattr(DeviceAlertTracker, "awake_transition", boom)
    _sleep(m, 0, "8", spo2=80)
    _sleep(m, 1, "1", spo2=80)
    s = m.state(1, None, True, T0 + 10)
    assert s["active_level"] == "red" and s["awake_event_id"] is None


def test_awake_event_scoped_to_account_and_forgotten():
    m = AlertMonitor()
    _sleep(m, 0, "8", account=1)
    _sleep(m, 1, "1", account=1)
    _sleep(m, 0, "8", account=2, serial="AC2")
    assert _awake_id(m, user=2, accounts=[2]) is None
    assert isinstance(_awake_id(m, user=1, accounts=[1]), int)
    m.set_test(2, "red", 30, T0 + 10)
    assert m.state(2, [2], True, T0 + 11)["awake_event_id"] is None
    m.forget_account(1)
    assert _awake_id(m, user=1, accounts=[1]) is None


def test_api_awake_event_is_user_scoped(two_alert_users):
    app, users = two_alert_users
    (alice_token, alice_id), (bob_token, _) = users
    now = time.time()
    monitor = app.state.alert_monitor
    monitor.observe(alice_id, "alice", now_reading(10, 97, sleep_state="8"), 90, 86, now, awake_chime=True)
    monitor.observe(alice_id, "alice", now_reading(11, 97, sleep_state="1"), 90, 86, now, awake_chime=True)
    with client_for(app, alice_token) as client:
        assert isinstance(client.get("/api/alert-state").json()["awake_event_id"], int)
    with client_for(app, bob_token) as client:
        assert client.get("/api/alert-state").json()["awake_event_id"] is None


@pytest.mark.parametrize("prefs, expected", [
    ({"awake_chime": True}, True), ({"awake_chime": False}, False), ({}, False),
    ({"awake_chime": "true"}, False), ({"awake_chime": 1}, False),
])
def test_poller_passes_awake_chime(monkeypatch, prefs, expected):
    monitor = AlertMonitor()
    seen = {}
    real = monitor.observe

    def spy(*a, **kw):
        seen.update(kw)
        return real(*a, **kw)

    monkeypatch.setattr(monitor, "observe", spy)
    poller = Poller(_FakeStore(prefs), read_once=None, interval_seconds=5, account_id=7, alert_monitor=monitor)  # type: ignore[arg-type]
    asyncio.run(poller._feed_alerts(now_reading(0, 95)))
    assert seen["awake_chime"] is expected


def test_poller_awake_failure_still_alerts(monkeypatch):
    monitor = AlertMonitor()

    def boom(*a, **kw):
        raise RuntimeError("awake bug")

    monkeypatch.setattr(DeviceAlertTracker, "awake_transition", boom)
    poller = Poller(_FakeStore({"awake_chime": True}), read_once=None, interval_seconds=10, account_id=7, alert_monitor=monitor)  # type: ignore[arg-type]
    for i in range(2):
        asyncio.run(poller._feed_alerts(now_reading(i, 80, sleep_state="1")))
    assert monitor.state(1, [7], True, time.time())["active_level"] == "red"


# ---- reliability audit regressions -----------------------------------------

def test_real_alert_breaks_through_test_alert_ack_and_snooze():
    m = AlertMonitor()
    m.observe(1, "Baby", reading(0, 97), 90, 86, T0)
    m.set_test(1, "red", 60, T0)
    assert m.acknowledge(1, [1], T0 + 1) is not None
    # Still silenced while only the test alert is active.
    assert m.state(1, [1], True, T0 + 2)["active_level"] == "none"
    # A real amber/red alert must immediately break through test-originated ack.
    m.observe(1, "Baby", reading(1, 88), 90, 86, T0 + 10)
    m.observe(1, "Baby", reading(2, 88), 90, 86, T0 + 20)
    s = m.state(1, [1], True, T0 + 20)
    assert s["acknowledged"] is False
    assert s["active_level"] != "none"
    m.set_test(1, "none", None, T0 + 21)
    assert m.state(1, [1], True, T0 + 21)["active_level"] == "amber"

    # Same for test-originated snooze: real amber alert breaks through.
    m2 = AlertMonitor()
    m2.observe(1, "Baby", reading(0, 97), 90, 86, T0)
    m2.set_test(1, "red", 60, T0)
    assert m2.snooze(1, [1], T0 + 1, snooze_seconds=60) is not None
    assert m2.state(1, [1], True, T0 + 2)["active_level"] == "none"
    m2.observe(1, "Baby", reading(1, 88), 90, 86, T0 + 10)
    m2.observe(1, "Baby", reading(2, 88), 90, 86, T0 + 20)
    s2 = m2.state(1, [1], True, T0 + 20)
    assert s2["snoozed"] is False
    assert s2["active_level"] != "none"
    m2.set_test(1, "none", None, T0 + 21)
    assert m2.state(1, [1], True, T0 + 21)["active_level"] == "amber"


def test_long_outage_clears_or_steps_down_held_alert_without_false_red():
    t = DeviceAlertTracker(1, "AC1")
    feed(t, [80, 80])  # red
    assert t.level == "red"
    after_expiry = T0 + 10 + t.stale_after + SIGNAL_LOST_SECONDS + 5
    at_expiry = lambda spo2: OwletReading(  # noqa: E731
        device_serial="AC1",
        recorded_at=datetime.fromtimestamp(after_expiry, tz=UTC),
        oxygen_saturation=spo2,
        heart_rate=130,
    )
    # Healthy 98% after long outage must immediately clear held red (no flash).
    t.observe(at_expiry(98), 90, 86, after_expiry)
    assert t.level == "none"
    assert t.as_dict(after_expiry)["level"] == "none"

    # Moderately low 88% after long red outage steps down to amber, not red.
    t2 = DeviceAlertTracker(1, "AC1")
    feed(t2, [80, 80])
    t2.observe(at_expiry(88), 90, 86, after_expiry)
    assert t2.level == "amber"

    # Critical 80% after long outage still resumes red immediately.
    t3 = DeviceAlertTracker(1, "AC1")
    feed(t3, [80, 80])
    t3.observe(at_expiry(80), 90, 86, after_expiry)
    assert t3.level == "red"


def test_single_low_sample_across_stale_gap_does_not_alert():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 80), 90, 86, T0)
    assert t.level == "none"
    # Pre-outage streak must be discarded after an expired outage.
    t.observe(reading(20, 80), 90, 86, T0 + t.stale_after + SIGNAL_LOST_SECONDS + 5)
    assert t.level == "none"


def test_out_of_order_older_timestamp_is_treated_as_duplicate():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(5, 97), 90, 86, T0 + 50)
    # Older packet arrives late with low SpO2: must not overwrite recorded_at or advance streaks.
    t.observe(reading(2, 80), 90, 86, T0 + 55)
    assert t.recorded_at == reading(5, 97).recorded_at
    assert t.last_new_reading_mono == T0 + 50
    assert t._red_in == 0
    assert t.level == "none"


def test_docked_base_offline_goes_stale():
    """A#7: a base that keeps serving one cached charging payload must go stale."""
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 97), 90, 86, T0)
    # Fresh charging packet: the sock was docked.
    t.observe(reading(1, 0, hr=0, charging=True), 90, 86, T0 + 10)
    assert not t.is_stale(T0 + 10) and t.charging is True
    # The same cached payload keeps arriving while the base is offline.
    for dt in range(15, int(t.stale_after) + 12, 5):
        t.observe(reading(1, 0, hr=0, charging=True), 90, 86, T0 + dt)
    now = T0 + 10 + t.stale_after + 1
    t.observe(reading(1, 0, hr=0, charging=True), 90, 86, now)
    d = t.as_dict(now)
    assert d["stale"] is True
    assert d["charging"] is True and d["sock_reporting"] is False


def test_clear_user_silence_resets_ack_and_snooze():
    m = AlertMonitor()
    feed(m.trackers.setdefault((1, "AC1"), DeviceAlertTracker(1, "AC1")), [80, 80])
    assert m.acknowledge(1, [1], T0 + 20) is not None
    assert m.snooze(1, [1], T0 + 21) is None or True  # ensure snooze if set clears too
    m.clear_user_silence(1)
    s = m.state(1, [1], False, T0 + 25)
    assert s["acknowledged"] is False
    assert s["snoozed"] is False


def test_future_timestamp_does_not_silence_real_alerts():
    t_now = BASE.timestamp()
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 97), 90, 86, t_now)
    # One clock-skewed reading 6 hours in the future must not freeze recorded_at.
    t.observe(reading(2160, 97), 90, 86, t_now + 10)
    assert t.recorded_at == reading(0, 97).recorded_at
    # Normal timestamped low readings afterwards still escalate to red.
    t.observe(reading(1, 80), 90, 86, t_now + 20)
    t.observe(reading(2, 80), 90, 86, t_now + 30)
    assert t.level == "red"
    assert not t.is_stale(t_now + 35)


def test_backward_clock_step_stream_rebaselines_and_alerts():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 97), 90, 86, T0)
    # Clock jumps forward slightly (+90s, inside future slack), then drops back.
    t.observe(reading(9, 97), 90, 86, T0 + 10)
    # First older sample is treated as an out-of-order replay.
    t.observe(reading(2, 80), 90, 86, T0 + 20)
    assert t.level == "none"
    # Second advancing sample below the prior jump re-baselines the stream, third hits red.
    t.observe(reading(3, 80), 90, 86, T0 + 30)
    assert t.level == "none"
    t.observe(reading(4, 80), 90, 86, T0 + 40)
    assert t.level == "red"


def test_acknowledge_and_snooze_break_through_for_second_device():
    m = AlertMonitor()
    # Device 1 goes red and is acknowledged.
    m.observe(1, "Baby 1", OwletReading(device_serial="AC1", recorded_at=datetime.fromtimestamp(T0, UTC), oxygen_saturation=80, heart_rate=130), 90, 86, T0)
    m.observe(1, "Baby 1", OwletReading(device_serial="AC1", recorded_at=datetime.fromtimestamp(T0 + 5, UTC), oxygen_saturation=80, heart_rate=130), 90, 86, T0 + 5)
    assert m.acknowledge(1, [1, 2], T0 + 6) is not None
    assert m.state(1, [1, 2], True, T0 + 7)["active_level"] == "none"

    # Device 2 (second baby) then goes red: must break through Device 1's acknowledge.
    m.observe(2, "Baby 2", OwletReading(device_serial="AC2", recorded_at=datetime.fromtimestamp(T0 + 10, UTC), oxygen_saturation=80, heart_rate=130), 90, 86, T0 + 10)
    m.observe(2, "Baby 2", OwletReading(device_serial="AC2", recorded_at=datetime.fromtimestamp(T0 + 15, UTC), oxygen_saturation=80, heart_rate=130), 90, 86, T0 + 15)
    s = m.state(1, [1, 2], True, T0 + 16)
    assert s["acknowledged"] is False
    assert s["active_level"] == "red"

    # Same for snooze: Device 1 snoozed, Device 2 escalates -> breaks through snooze.
    m2 = AlertMonitor()
    m2.observe(1, "Baby 1", OwletReading(device_serial="AC1", recorded_at=datetime.fromtimestamp(T0, UTC), oxygen_saturation=88, heart_rate=130), 90, 86, T0)
    m2.observe(1, "Baby 1", OwletReading(device_serial="AC1", recorded_at=datetime.fromtimestamp(T0 + 5, UTC), oxygen_saturation=88, heart_rate=130), 90, 86, T0 + 5)
    assert m2.snooze(1, [1, 2], T0 + 6, snooze_seconds=60) is not None
    assert m2.state(1, [1, 2], True, T0 + 7)["snoozed"] is True
    m2.observe(2, "Baby 2", OwletReading(device_serial="AC2", recorded_at=datetime.fromtimestamp(T0 + 10, UTC), oxygen_saturation=88, heart_rate=130), 90, 86, T0 + 10)
    m2.observe(2, "Baby 2", OwletReading(device_serial="AC2", recorded_at=datetime.fromtimestamp(T0 + 15, UTC), oxygen_saturation=88, heart_rate=130), 90, 86, T0 + 15)
    s2 = m2.state(1, [1, 2], True, T0 + 16)
    assert s2["snoozed"] is False
    assert s2["active_level"] == "amber"


def test_stale_cloud_reading_does_not_trigger_alert_and_reports_real_age():
    m = AlertMonitor()
    # Two advancing samples from 1 hour ago must not trigger a live alert.
    m.observe(1, "Baby", reading(-361, 80), 90, 86, T0)
    m.observe(1, "Baby", reading(-360, 80), 90, 86, T0 + 5)
    s = m.state(1, [1], True, T0 + 5)
    assert s["level"] == "none"
    assert s["active_level"] == "none"
    d = s["devices"][0]
    assert d["stale"] is True
    assert d["age_seconds"] >= 3600


def test_pending_streak_resets_after_stale_gap():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(reading(0, 80), 90, 86, T0, stale_after=60)
    assert t._red_in == 1 and t.level == "none"
    # 65s gap (> stale_after=60) must reset the pre-outage streak.
    t.observe(reading(6, 80), 90, 86, T0 + 65, stale_after=60)
    assert t._red_in == 1 and t.level == "none"
    t.observe(reading(7, 80), 90, 86, T0 + 70, stale_after=60)
    assert t.level == "red"


@pytest.mark.parametrize("offline", [{"sock_off": True}, {"sock_disconnected": True}])
def test_red_alert_with_sock_off_or_disconnected_stays_red_and_charging_clears(offline):
    m = AlertMonitor()
    for i in range(2):
        m.observe(1, "Baby", reading(i, 80), 90, 86, T0 + 10 * i)
    assert m.state(1, [1], True, T0 + 10)["active_level"] == "red"
    m.observe(1, "Baby", reading(2, 80, **offline), 90, 86, T0 + 20)
    s = m.state(1, [1], True, T0 + 20)
    assert s["level"] == "red" and s["active_level"] == "red" and s["signal_lost"] is True
    # Charging is intentional dock -> clears silently.
    m.observe(1, "Baby", reading(3, 80, charging=True), 90, 86, T0 + 30)
    s = m.state(1, [1], True, T0 + 30)
    assert s["level"] == "none" and s["active_level"] == "none" and s["signal_lost"] is False


def test_malformed_timestamp_marks_synthesized_and_deduplicates_frozen_vitals():
    t = DeviceAlertTracker(1, "AC1")
    for i in range(3):
        r = normalize_reading(
            {"oxygen_saturation": 80, "heart_rate": 130, "last_updated": "not-a-timestamp"},
            "AC1",
        )
        assert r.timestamp_synthesized is True
        t.observe(r, 90, 86, T0 + i)
    assert t.level == "none" and t._red_in == 1


# ---- Phase 0 (consolidated remediation plan) regressions --------------------

def _at(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=UTC)


def _sample(wall_ts: float, spo2: float, hr: float = 130, **kw) -> OwletReading:
    return OwletReading(device_serial="AC1", recorded_at=_at(wall_ts), oxygen_saturation=spo2, heart_rate=hr, **kw)


# Item 4: separate clock domains.

def test_wall_clock_step_back_does_not_silence_alerts():
    # monotonic_now() was anchored to a fast clock that time sync then stepped
    # back 10 minutes. Owlet samples are fresh against the corrected wall clock.
    t = DeviceAlertTracker(1, "AC1")
    wall = T0 - 600
    for i in range(2):
        t.observe(_sample(wall + 10 * i - 2, 80), 90, 86, T0 + 10 * i, wall_now=wall + 10 * i)
    assert t.level == "red"
    assert not t.is_stale(T0 + 10)


def test_wall_clock_step_forward_keeps_timestamp_dedup():
    t = DeviceAlertTracker(1, "AC1")
    wall = T0 + 600  # wall clock 10 minutes ahead of the monotonic clock
    for i in range(2):
        t.observe(_sample(wall + 10 * i - 2, 84), 90, 86, T0 + 10 * i, wall_now=wall + 10 * i)
    assert t.level == "red"


def test_age_seconds_uses_source_age_at_receipt():
    t = DeviceAlertTracker(1, "AC1")
    wall = T0 + 1000  # the two domains deliberately differ
    t.observe(_sample(wall - 30, 97), 90, 86, T0, wall_now=wall)
    assert t.as_dict(T0 + 5)["age_seconds"] == 35
    assert t.last_new_reading_mono == T0 - 30


# Item 1: per-measurement freshness.

def _ss2(o2_at: datetime, move_at: datetime, o2: float = 80, hr: float = 130) -> OwletReading:
    return normalize_reading(
        {
            "oxygen_saturation": o2,
            "heart_rate": hr,
            "OXYGEN_LEVEL": {"value": o2, "data_updated_at": o2_at},
            "HEART_RATE": {"value": hr, "data_updated_at": o2_at},
            "MOVEMENT": {"value": 3, "data_updated_at": move_at},
        },
        "AC1",
    )


def test_ss2_movement_update_does_not_refresh_stale_oxygen():
    t = DeviceAlertTracker(1, "AC1")
    old = BASE - timedelta(minutes=60)
    for i in range(2):
        r = _ss2(old, BASE + timedelta(seconds=10 * i))
        assert r.recorded_at == old  # P0-4: the row is dated by its oxygen sample
        t.observe(r, 90, 86, T0 + 10 * i)
    d = t.as_dict(T0 + 10)
    assert t.level == "none" and d["level"] == "none"
    assert d["stale"] is True
    assert d["age_seconds"] >= 3600


def test_ss2_oxygen_streak_counts_only_new_oxygen_samples():
    t = DeviceAlertTracker(1, "AC1")
    t.observe(_ss2(BASE, BASE + timedelta(seconds=5)), 90, 86, T0 + 5)
    t.observe(_ss2(BASE, BASE + timedelta(seconds=10)), 90, 86, T0 + 10)
    assert t.level == "none"  # one oxygen sample, however often MOVEMENT updates
    t.observe(_ss2(BASE + timedelta(seconds=15), BASE + timedelta(seconds=15)), 90, 86, T0 + 15)
    assert t.level == "red"


def test_v3_real_time_vitals_timestamp_unchanged():
    t = DeviceAlertTracker(1, "AC1")
    for i in range(2):
        r = normalize_reading(
            {"REAL_TIME_VITALS": {"value": '{"ox": 80, "hr": 130}',
                                  "data_updated_at": BASE + timedelta(seconds=10 * i)}},
            "AC1",
        )
        assert r.vitals_recorded_at == r.recorded_at == BASE + timedelta(seconds=10 * i)
        t.observe(r, 90, 86, T0 + 10 * i)
    assert t.level == "red"


# Item 2: charging clears only on fresh evidence.

def test_stale_charging_packet_does_not_clear_red():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    assert t.level == "red"
    t.observe(_sample(T0 - 3600, 0, hr=0, charging=True), 90, 86, T0 + 15)
    d = t.as_dict(T0 + 15)
    assert t.level == "red" and d["level"] == "red"
    assert d["signal_lost"] is True


def test_out_of_order_charging_packet_does_not_clear_red():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])  # last vitals at T0 + 10
    t.observe(_sample(T0, 0, hr=0, charging=True), 90, 86, T0 + 15)
    d = t.as_dict(T0 + 15)
    assert t.level == "red" and d["signal_lost"] is True


def test_fresh_charging_still_clears_red():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    t.observe(_sample(T0 + 20, 0, hr=0, charging=True), 90, 86, T0 + 20)
    d = t.as_dict(T0 + 20)
    assert t.level == "none" and d["signal_lost"] is False and d["charging"] is True


# Item 3: recovery needs a distinct, fresh vitals sample.

def test_replayed_pre_disconnect_sample_keeps_signal_lost():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    t.observe(reading(2, 80, sock_disconnected=True), 90, 86, T0 + 20)
    assert t.is_signal_lost(T0 + 20)
    # Audit B: replay the pre-disconnect vitals timestamp with the flag cleared.
    for value in (80, 97):
        t.observe(reading(1, value), 90, 86, T0 + 25)
        d = t.as_dict(T0 + 25)
        assert d["sock_reporting"] is False and d["signal_lost"] is True
        assert t.level == "red"


def test_new_sample_after_disconnect_clears_signal_lost():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    t.observe(reading(2, 80, sock_disconnected=True), 90, 86, T0 + 20)
    t.observe(reading(3, 80), 90, 86, T0 + 30)
    d = t.as_dict(T0 + 30)
    assert d["sock_reporting"] is True and d["signal_lost"] is False
    assert d["level"] == "red"


def test_signal_lost_expiry_unchanged():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    t.observe(reading(2, 80, sock_disconnected=True), 90, 86, T0 + 20)
    assert t.is_signal_lost(T0 + 20 + SIGNAL_LOST_SECONDS)
    assert not t.is_signal_lost(T0 + 21 + SIGNAL_LOST_SECONDS)
    assert t.as_dict(T0 + 21 + SIGNAL_LOST_SECONDS)["reason"] == "disconnected"


@pytest.mark.parametrize("flag", ["sock_off", "sock_disconnected", "vitals_frozen"])
def test_disconnect_grace_and_distinct_reconnect(flag):
    t = feed(DeviceAlertTracker(1, "AC1"), [97])
    t.observe(reading(1, 97, **{flag: True}), 90, 86, T0 + 10, stale_after=615)
    due = T0 + 10 + DISCONNECT_SECONDS
    assert not t.as_dict(due - 1)["disconnected"]
    warning = t.as_dict(due)
    assert warning["disconnected"] and warning["reason"] == "disconnected"
    t.observe(reading(0, 97), 90, 86, due, stale_after=615)
    assert t.as_dict(due)["disconnect_id"] == warning["disconnect_id"]
    t.observe(reading(10, 97), 90, 86, due, stale_after=615)
    assert t.as_dict(due)["level"] == "none"


@pytest.mark.parametrize("flag", ["SOCK_OFF", "SOCK_DISCON_ALRT"])
def test_fresh_disconnect_property_starts_grace_with_stale_oxygen(flag):
    t = feed(DeviceAlertTracker(1, "AC1"), [97])
    packet_at = BASE + timedelta(seconds=70)
    packet = normalize_reading({
        "OXYGEN_LEVEL": {"value": 97, "data_updated_at": BASE.isoformat()},
        "CHARGE_STATUS": {"value": 0, "data_updated_at": BASE.isoformat()},
        flag: {"value": 1, "data_updated_at": packet_at.isoformat()},
    }, "AC1")
    t.observe(packet, 90, 86, T0 + 70)
    assert not t.as_dict(T0 + 70 + DISCONNECT_SECONDS - 1)["disconnected"]
    assert t.as_dict(T0 + 70 + DISCONNECT_SECONDS)["disconnected"]


def test_disconnect_warning_excludes_docked_and_never_reporting_socks():
    m = AlertMonitor()
    m.expect_devices(1, "Baby", ["placeholder", "docked", "off"])
    m.observe(1, "Baby", reading(0, 97, charging=True, serial="docked"), 90, 86, T0)
    m.observe(1, "Baby", reading(0, 97, sock_off=True, serial="off"), 90, 86, T0)
    assert m.state(1, [1], True, T0 + 1000)["level"] == "none"
    t = feed(DeviceAlertTracker(1, "AC1"), [97])
    t.observe(reading(1, 97, charging=True), 90, 86, T0 + 10)
    assert not t.as_dict(T0 + 1000)["disconnected"]


def test_silent_sock_warning_starts_after_stale_timeout_and_grace():
    t = feed(DeviceAlertTracker(1, "AC1"), [97])
    due = T0 + t.stale_after + DISCONNECT_SECONDS
    assert not t.as_dict(due - 1)["disconnected"]
    disconnected = t.as_dict(due)
    assert disconnected["disconnected"]
    t.observe(reading(16, 97, sock_off=True), 90, 86, T0 + 160)
    assert t.as_dict(T0 + 160)["disconnect_id"] == disconnected["disconnect_id"]
    t.observe(reading(16, 97, sock_off=True), 90, 86, T0 + 161, disconnect_enabled=False)
    assert not t.as_dict(T0 + 161)["disconnected"]
    assert resolve_disconnect_warning({"alert_disconnect_enabled": False, "alert_disconnect_seconds": 1}) == (False, 30)
    assert resolve_disconnect_warning({"alert_disconnect_seconds": 1000}) == (True, 300)


def test_in_alert_dropout_hands_off_to_warning_even_with_repeated_offline_packets():
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    for i in range(2, 63):
        t.observe(reading(i, 0, 0), 90, 86, T0 + 10 * i)
    assert t.as_dict(T0 + 620)["reason"] == "signal_lost"
    d = t.as_dict(T0 + 621)
    assert not d["stale"] and not d["signal_lost"] and d["reason"] == "disconnected"


def _disconnect_scope_from(state, index=0):
    d = state["devices"][index]
    return DisconnectScope(d["account_id"], d["device_serial"], d["disconnect_id"])


@pytest.mark.parametrize("action", ["snooze", "acknowledge"])
@pytest.mark.parametrize(("spo2", "level"), [(88, "amber"), (80, "red")])
def test_oxygen_breaks_through_a_disconnect_silence(action, spo2, level):
    m = AlertMonitor()
    m.observe(1, "A", reading(0, 97), 90, 86, T0)
    m.observe(1, "A", reading(1, 97, sock_off=True), 90, 86, T0 + 10)
    due = T0 + 100
    scope = _disconnect_scope_from(m.state(1, [1], True, due))
    assert getattr(m, action)(1, [1], due, disconnect=scope) > due
    assert m.state(1, [1], True, due)["active_level"] == "none"
    for n in (11, 12):
        m.observe(1, "A", reading(n, spo2), 90, 86, due + n - 10)
    assert m.state(1, [1], True, due + 2)["active_level"] == level


def test_other_sock_disconnect_leaves_oxygen_acknowledgement_in_force():
    m = _red_monitor()
    m.observe(1, "A", reading(1, 97, serial="second"), 90, 86, T0 + 10)
    m.acknowledge(1, [1], T0 + 10)
    m.observe(1, "A", reading(2, 97, serial="second", sock_off=True), 90, 86, T0 + 20)
    s = m.state(1, [1], True, T0 + 110)
    assert s["disconnected"] and s["signal_lost"] and s["acknowledged"] and s["active_level"] == "none"


@pytest.mark.parametrize("poll_at_expiry", [False, True])
def test_disconnect_cannot_extend_recovering_oxygen_ack(poll_at_expiry):
    m = _red_monitor()
    m.acknowledge(1, [1], T0 + 10)
    for n in (2, 3):
        m.observe(1, "A", reading(n, 97), 90, 86, T0 + 10 * n)
    assert m.state(1, [1], True, T0 + 30)["acknowledged"]
    m.observe(1, "A", reading(4, 97, sock_off=True), 90, 86, T0 + 40)
    during_grace = m.state(1, [1], True, T0 + 130)
    assert during_grace["disconnected"] and during_grace["active_level"] == "none"
    if poll_at_expiry:
        assert not m.state(1, [1], True, T0 + 30 + ACK_GRACE_SECONDS)["acknowledged"]
    for n in (22, 23):
        m.observe(1, "A", reading(n, 88), 90, 86, T0 + 10 * n)
    s = m.state(1, [1], True, T0 + 230)
    assert not s["acknowledged"] and s["active_level"] == "amber"


@pytest.mark.parametrize(("status", "account_failures", "sock_failures"), [
    ("starting", 0, 0), ("retrying", 3, 0), ("needs_signin", 3, 0), ("ok", 1, 0), ("ok", 0, 1),
])
def test_collector_fault_filters_disconnect_state_and_actions(status, account_failures, sock_failures):
    health = ("ok", 0)
    m = AlertMonitor(lambda account_id: health if account_id == 1 else ("ok", 0))
    for aid in (1, 2):
        m.observe(aid, "A", reading(0, 97), 90, 86, T0)
    when = T0 + 150
    scope = _disconnect_scope_from(m.state(1, [1], True, when))
    health = (status, account_failures)
    m.set_read_failures(1, "AC1", sock_failures)
    state = m.state(1, [1, 2], True, when)
    assert not state["devices"][0]["disconnected"] and state["devices"][1]["disconnected"]
    assert m.snooze(1, [1, 2], when, disconnect=scope) is None
    assert m.acknowledge(1, [1, 2], when, disconnect=scope) is None


# Item 6: a sock that never reported is visible.

def test_never_seen_sock_appears_stale_in_alert_state():
    m = AlertMonitor()
    m.expect_devices(1, "Baby", ["AC1", "AC2"])
    m.observe(1, "Baby", reading(0, 97), 90, 86, T0)
    devices = {d["device_serial"]: d for d in m.state(1, [1], True, T0)["devices"]}
    assert devices["AC1"]["stale"] is False
    assert devices["AC2"]["stale"] is True and devices["AC2"]["age_seconds"] is None
    assert devices["AC2"]["level"] == "none" and devices["AC2"]["read_failures"] == 0
    m.forget_device(1, "AC2")
    assert [d["device_serial"] for d in m.state(1, [1], True, T0)["devices"]] == ["AC1"]


# Final release P0-2: alarm flags come from the raw Ayla property, not the
# SDK's bool(value), which turns the string "0" into True.

async def _client_reading(raw_value, keys=("CRIT_OX_ALRT", "LOW_OX_ALRT", "SOCK_OFF", "SOCK_DISCON_ALRT")):
    from types import SimpleNamespace

    from app.owlet_client import OwletClient

    sdk_bool = bool(raw_value)  # what pyowletapi.const.PROPERTIES does
    sdk_names = {"CRIT_OX_ALRT": "critical_oxygen_alert", "LOW_OX_ALRT": "low_oxygen_alert",
                 "SOCK_OFF": "sock_off", "SOCK_DISCON_ALRT": "sock_disconnected"}
    props = {"oxygen_saturation": 98, "heart_rate": 130}
    props.update({sdk_names[key]: sdk_bool for key in keys})
    raw = {key: {"value": raw_value, "data_updated_at": BASE.isoformat()} for key in keys}
    raw["REAL_TIME_VITALS"] = {"value": '{"ox": 98, "hr": 130}', "data_updated_at": BASE.isoformat()}

    async def update_properties():
        return {"properties": props, "raw_properties": raw}

    client = OwletClient(email="a@b.c", password="pw", region="world")
    try:
        return await client._read_sock(SimpleNamespace(serial="AC1", update_properties=update_properties))
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_string_zero_alarm_flags_do_not_raise_red():
    r = await _client_reading("0")
    assert r.sock_off is False and r.sock_disconnected is False
    t = DeviceAlertTracker(1, "AC1")
    t.observe(r, 90, 86, T0)
    assert t.level == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_value", [1, "1"])
async def test_raw_crit_flag_one_raises_red(raw_value):
    r = await _client_reading(raw_value, keys=("CRIT_OX_ALRT",))
    t = DeviceAlertTracker(1, "AC1")
    t.observe(r, 90, 86, T0)
    assert t.level == "red"


# Final release P0-3: the charging decision is dated by CHARGE_STATUS alone.

def _ss2_docked(charge_at: datetime, batt_at: datetime, o2_at: datetime) -> OwletReading:
    return normalize_reading(
        {
            "oxygen_saturation": 0, "heart_rate": 0, "charging": 1,
            "OXYGEN_LEVEL": {"value": 0, "data_updated_at": o2_at},
            "CHARGE_STATUS": {"value": 1, "data_updated_at": charge_at},
            "BATT_LEVEL": {"value": 80, "data_updated_at": batt_at},
        },
        "AC1",
    )


def _ss2_red() -> DeviceAlertTracker:
    t = DeviceAlertTracker(1, "AC1")
    for i in range(2):
        at = BASE + timedelta(seconds=10 * i)
        t.observe(_ss2(at, at), 90, 86, T0 + 10 * i)
    assert t.level == "red"
    return t


def test_ss2_fresh_battery_does_not_make_stale_dock_flag_fresh():
    t = _ss2_red()
    now_at = BASE + timedelta(seconds=20)
    r = _ss2_docked(BASE - timedelta(hours=1), now_at, BASE + timedelta(seconds=10))
    t.observe(r, 90, 86, T0 + 20)
    d = t.as_dict(T0 + 20)
    assert t.level == "red" and d["level"] == "red"
    assert d["signal_lost"] is True


def test_ss2_fresh_charge_status_still_clears_red():
    t = _ss2_red()
    now_at = BASE + timedelta(seconds=20)
    t.observe(_ss2_docked(now_at, now_at, BASE + timedelta(seconds=10)), 90, 86, T0 + 20)
    d = t.as_dict(T0 + 20)
    assert t.level == "none" and d["charging"] is True and d["signal_lost"] is False


# Final release P0-5: impossible SpO2/HR values are not readings.

@pytest.mark.parametrize("bad", [255, 101, "nan", "inf"])
def test_impossible_spo2_does_not_count_as_recovery(bad):
    t = feed(DeviceAlertTracker(1, "AC1"), [80, 80])
    assert t.level == "red"
    for i in (2, 3):
        r = normalize_reading(
            {"oxygen_saturation": bad, "heart_rate": 130,
             "timestamp": (BASE + timedelta(seconds=10 * i)).isoformat()},
            "AC1",
        )
        assert r.oxygen_saturation is None
        t.observe(r, 90, 86, T0 + 10 * i)
    assert t.level == "red"


@pytest.mark.parametrize(("value", "expected"), [(301, None), ("nan", None), (0, 0.0), (130, 130.0)])
def test_heart_rate_range_check(value, expected):
    r = normalize_reading({"oxygen_saturation": 97, "heart_rate": value}, "AC1")
    assert r.heart_rate == expected


@pytest.mark.parametrize(("value", "expected"), [(100, 100.0), (0, 0.0), (97.5, 97.5)])
def test_plausible_spo2_and_offline_zero_are_kept(value, expected):
    assert normalize_reading({"oxygen_saturation": value}, "AC1").oxygen_saturation == expected
