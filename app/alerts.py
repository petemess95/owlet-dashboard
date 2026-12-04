"""Amber/red oxygen alert engine for the desktop widget and monitor-flash overlay.

The server is the single source of truth for the alert level and the snooze, so
the widget, overlay and tray always agree. Everything here is a pure in-memory
state machine: every method takes ``now`` (epoch seconds) so tests control time.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from app.models import OwletReading, raw_flag_active
from app.quality import is_offline_reading

ENTER_READINGS = 2     # consecutive distinct readings needed to enter a level
EXIT_READINGS = 2      # consecutive distinct readings needed to leave a level
HYSTERESIS = 1         # to leave a level SpO2 must reach threshold + HYSTERESIS
STALE_SECONDS = 60     # no new reading for this long -> device is stale
SNOOZE_SECONDS = 15
# A device that goes quiet mid-alert warns "signal lost" for this long after it
# turns stale, then falls back to plain "no data" so the overlay can't run forever.
SIGNAL_LOST_SECONDS = 600
# Per-account overrides (dashboard_preferences) are clamped into these ranges on
# write and again on read, so a bad stored value can never disable an alert.
SNOOZE_MIN_SECONDS = 5
SNOOZE_MAX_SECONDS = 120
STALE_MIN_SECONDS = 30
STALE_MAX_SECONDS = 300
TEST_DEFAULT_SECONDS = 20
TEST_MIN_SECONDS = 5
TEST_MAX_SECONDS = 120
ACK_GRACE_SECONDS = 180  # silence kept after recovery while acknowledged
ACK_MAX_SECONDS = 600  # hard cap on an acknowledge, from when it was pressed
TEST_SERIAL = "TEST"
FUTURE_TIMESTAMP_SLACK_SECONDS = 120.0
# Soft "awake" chime: at most one per device in this window, measured from the
# last event that fired. It never touches the oxygen alert state.
AWAKE_MIN_INTERVAL_SECONDS = 300
ASLEEP_STATES = ("8", "15")
AWAKE_STATE = "1"
INACTIVE_STATE = "0"

LEVELS = ("none", "amber", "red")
_RANK = {name: i for i, name in enumerate(LEVELS)}

CRIT_FLAGS = ("CRIT_OX_ALRT", "critical_oxygen_alert")
LOW_FLAGS = ("LOW_OX_ALRT", "low_oxygen_alert")
logger = logging.getLogger(__name__)
_WALL_ORIGIN = time.time()
_MONO_ORIGIN = time.monotonic()


def monotonic_now() -> float:
    """Epoch-anchored monotonic seconds; immune to NTP/DST wall-clock jumps."""
    return _WALL_ORIGIN + (time.monotonic() - _MONO_ORIGIN)


def _to_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clamp_setting_seconds(value: object, default: int, low: int, high: int) -> int:
    """A finite number (not a bool) clamped into [low, high]; anything else -> default."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if not math.isfinite(value):
        return default
    return max(low, min(high, int(value)))


def resolve_alert_timing(preferences: object) -> tuple[int, int]:
    """(snooze_seconds, stale_seconds) for one account's dashboard_preferences."""
    prefs = preferences if isinstance(preferences, dict) else {}
    snooze = clamp_setting_seconds(
        prefs.get("alert_snooze_seconds"), SNOOZE_SECONDS, SNOOZE_MIN_SECONDS, SNOOZE_MAX_SECONDS
    )
    stale = clamp_setting_seconds(
        prefs.get("alert_stale_seconds"), STALE_SECONDS, STALE_MIN_SECONDS, STALE_MAX_SECONDS
    )
    return snooze, stale


def _worst(levels: list[str]) -> str:
    return max(levels, key=lambda lvl: _RANK[lvl], default="none")


def _real_worst(devices: list[dict[str, Any]]) -> str:
    return _worst([d["level"] for d in devices if d.get("device_serial") != TEST_SERIAL])


@dataclass
class DeviceAlertTracker:
    account_id: int
    device_serial: str
    account_name: str = ""
    level: str = "none"
    reason: str | None = None
    spo2: float | None = None
    heart_rate: float | None = None
    recorded_at: datetime | None = None
    last_new_reading_wall: float | None = None
    last_observed_wall: float | None = None
    sock_reporting: bool = True
    charging: bool = False
    warn_threshold: int = 90
    critical_threshold: int = 86
    stale_after: float = STALE_SECONDS
    # consecutive-reading streaks
    _amber_in: int = 0
    _red_in: int = 0
    _amber_out: int = 0
    _red_out: int = 0
    _last_sample_key: tuple[Any, ...] | None = field(default=None, repr=False)
    _last_rejected_ts: datetime | None = field(default=None, repr=False)
    _warned_missing_timestamp: bool = field(default=False, repr=False)
    _signal_lost_since: float | None = field(default=None, repr=False)
    # Soft awake event (separate from the oxygen alert state above).
    _last_observe_new: bool = field(default=False, repr=False)
    _prev_sleep_state: str | None = field(default=None, repr=False)
    awake_event_id: int | None = None
    awake_event_at: float | None = None

    def _reset_streaks(self) -> None:
        self._amber_in = self._red_in = self._amber_out = self._red_out = 0

    def observe(
        self,
        reading: OwletReading,
        warn: int,
        critical: int,
        now: float,
        *,
        stale_after: float = STALE_SECONDS,
    ) -> None:
        # Capture staleness before updating wall clocks for this poll.
        prev_rec_utc = _to_utc(self.recorded_at) if self.recorded_at is not None else None
        was_stale = (
            self.last_new_reading_wall is not None
            and (now - self.last_new_reading_wall) > self.stale_after
        )
        was_expired = (
            self.last_new_reading_wall is not None
            and (now - self.last_new_reading_wall) > (self.stale_after + SIGNAL_LOST_SECONDS)
        ) or (
            self._signal_lost_since is not None
            and (now - self._signal_lost_since) > SIGNAL_LOST_SECONDS
        )

        # 1. Count distinct samples once, but always process status/alarm flags:
        # those properties can change without a new vitals timestamp.
        raw = reading.raw or {}
        crit_flag = raw_flag_active(raw, *CRIT_FLAGS)
        low_flag = raw_flag_active(raw, *LOW_FLAGS)
        vitals_key = ("vitals", reading.oxygen_saturation, reading.heart_rate,
                      crit_flag, low_flag, reading.charging,
                      reading.sock_off, reading.sock_disconnected)
        rec_utc = _to_utc(reading.recorded_at)
        future_untrusted = (
            not reading.timestamp_synthesized
            and rec_utc.timestamp() > now + FUTURE_TIMESTAMP_SLACK_SECONDS
        )
        source_stale = (
            not reading.timestamp_synthesized
            and not future_untrusted
            and (now - rec_utc.timestamp()) > stale_after
        )
        if source_stale:
            self._last_observe_new = False
            self.last_observed_wall = now
            self.warn_threshold = warn
            self.critical_threshold = critical
            self.stale_after = stale_after
            if prev_rec_utc is None or rec_utc > prev_rec_utc:
                self.recorded_at = rec_utc
            if self.last_new_reading_wall is None or rec_utc.timestamp() > self.last_new_reading_wall:
                self.last_new_reading_wall = rec_utc.timestamp()
            if reading.charging:
                self.sock_reporting = False
                self.charging = True
                self.level = "none"
                self.reason = None
                self._signal_lost_since = None
                self._reset_streaks()
            elif self.level == "none":
                self._red_in = self._amber_in = 0
            return

        if reading.timestamp_synthesized or future_untrusted:
            sample_key = vitals_key
            if reading.timestamp_synthesized and not self._warned_missing_timestamp:
                logger.warning(
                    "Missing Owlet timestamp for account_id=%s device=%s; deduplicating alert samples by vitals and flags",
                    self.account_id, self.device_serial,
                )
                self._warned_missing_timestamp = True
            duplicate = sample_key == self._last_sample_key
            if not duplicate:
                self._last_rejected_ts = None
        else:
            sample_key = ("timestamp", reading.recorded_at)
            cur_utc = prev_rec_utc
            if cur_utc is not None and rec_utc < cur_utc:
                if self._last_rejected_ts is not None and rec_utc > self._last_rejected_ts:
                    # Consecutive advancing timestamps below a prior clock jump: re-baseline.
                    duplicate = False
                    self._last_rejected_ts = None
                else:
                    duplicate = True
                    self._last_rejected_ts = rec_utc
            else:
                duplicate = (sample_key == self._last_sample_key) or (
                    cur_utc is not None and rec_utc == cur_utc
                )
                if not duplicate:
                    self._last_rejected_ts = None
        self._last_observe_new = not duplicate
        self.last_observed_wall = now
        self.warn_threshold = warn
        self.critical_threshold = critical
        self.stale_after = stale_after
        self.heart_rate = reading.heart_rate if reading.heart_rate and reading.heart_rate > 0 else None

        # 2. Charging clears an alert silently; unexpected offline/disconnect during an
        # active alert enters signal_lost and preserves the alert level.
        if reading.charging:
            if not duplicate:
                self._last_sample_key = sample_key
                if not future_untrusted:
                    self.recorded_at = reading.recorded_at
                self.last_new_reading_wall = (
                    now if (reading.timestamp_synthesized or future_untrusted) else min(now, rec_utc.timestamp())
                )
            self.sock_reporting = False
            self.charging = True
            self.level = "none"
            self.reason = None
            self._signal_lost_since = None
            self._reset_streaks()
            return

        if is_offline_reading(reading) or reading.oxygen_saturation is None:
            self.sock_reporting = False
            self.charging = False
            if self.level in ("amber", "red"):
                if self._signal_lost_since is None:
                    self._signal_lost_since = now
                return
            self._signal_lost_since = None
            self._reset_streaks()
            return

        if not duplicate:
            self._last_sample_key = sample_key
            if not future_untrusted:
                self.recorded_at = reading.recorded_at
            self.last_new_reading_wall = (
                now if (reading.timestamp_synthesized or future_untrusted) else min(now, rec_utc.timestamp())
            )
        self.sock_reporting = True
        self.charging = False
        self._signal_lost_since = None

        spo2 = float(reading.oxygen_saturation)
        self.spo2 = spo2

        gap_stale = was_stale or (
            prev_rec_utc is not None
            and not reading.timestamp_synthesized
            and not future_untrusted
            and (rec_utc - prev_rec_utc).total_seconds() > stale_after
        )
        if not duplicate:
            if gap_stale and self.level == "none":
                # Discard pre-outage sub-threshold streaks once the stream goes stale
                # so 1 post-outage sample cannot pair with 1 pre-outage sample.
                self._red_in = self._amber_in = 0
            if was_expired and self.level in ("amber", "red"):
                # Clear or step down held alerts after a long outage if the first
                # returning reading shows safe or improved SpO2; if still below
                # critical, keep the held red alert so it resumes immediately.
                if spo2 >= warn + HYSTERESIS and not low_flag and not crit_flag:
                    self.level, self.reason = "none", None
                    self._reset_streaks()
                elif self.level == "red" and spo2 >= critical + HYSTERESIS and not crit_flag:
                    self.level = "amber"
                    self.reason = "owlet_flag" if low_flag else "below_threshold"
                    self._red_in = self._red_out = 0

        # 3. Streaks only advance on distinct readings. Red also counts as amber.
        if not duplicate:
            # Flags qualify immediately and must not count as threshold evidence.
            red_tier = spo2 < critical
            amber_tier = spo2 < warn
            self._red_in = self._red_in + 1 if red_tier else 0
            self._amber_in = self._amber_in + 1 if amber_tier else 0
            self._red_out = self._red_out + 1 if (spo2 >= critical + HYSTERESIS and not crit_flag) else 0
            self._amber_out = self._amber_out + 1 if (spo2 >= warn + HYSTERESIS and not low_flag and not crit_flag) else 0

        # 4. Choose the highest qualifying target; a low flag must never delay red.
        # Duplicate samples may escalate through flags, never through thresholds.
        red_threshold = not duplicate and spo2 < critical and self._red_in >= ENTER_READINGS
        amber_threshold = not duplicate and spo2 < warn and self._amber_in >= ENTER_READINGS
        if crit_flag or red_threshold:
            target = "red"
            reason = "below_threshold" if red_threshold else "owlet_flag"
        elif low_flag or amber_threshold:
            target = "amber"
            reason = "below_threshold" if amber_threshold else "owlet_flag"
        else:
            target, reason = "none", None
        if _RANK[target] > _RANK[self.level]:
            self.level, self.reason = target, reason
            return

        if duplicate:
            return

        # 5. De-escalate. A reading exactly at the threshold holds the level.
        if self.level == "red" and self._red_out >= EXIT_READINGS:
            if self._amber_out >= EXIT_READINGS:
                self.level, self.reason = "none", None
            else:
                self.level = "amber"
                self.reason = "owlet_flag" if low_flag else "below_threshold"
        elif self.level == "amber" and self._amber_out >= EXIT_READINGS:
            self.level, self.reason = "none", None

        # A held level may now be supported by a different condition, or by none
        # while hysteresis waits out the exit readings. Only the explanation
        # changes here.
        if self.level in ("amber", "red"):
            red = self.level == "red"
            flag = crit_flag if red else low_flag
            threshold = red_threshold if red else amber_threshold
            still_low = spo2 < (critical if red else warn)
            if flag and not threshold:
                self.reason = "owlet_flag"
            elif threshold or still_low:
                self.reason = "below_threshold"
            else:
                self.reason = "recovering"

    def awake_transition(self, reading: OwletReading) -> bool:
        """Update the remembered sleep state for the sample just observed and
        say whether it is an asleep -> awake transition. Call only after
        observe(); reads (never writes) the oxygen-alert fields."""
        if not self._last_observe_new:
            return False
        if not self.sock_reporting or self.charging:
            self._prev_sleep_state = None
            return False
        state = reading.sleep_state
        state = None if state is None else str(state)
        if state in ASLEEP_STATES:
            self._prev_sleep_state = state
            return False
        if state == INACTIVE_STATE:
            self._prev_sleep_state = None
            return False
        if state == AWAKE_STATE:
            was_asleep = self._prev_sleep_state in ASLEEP_STATES
            self._prev_sleep_state = state
            return was_asleep
        return False  # unknown / None: neither triggers nor resets

    def is_stale(self, now: float) -> bool:
        if not self.sock_reporting:
            return self.last_observed_wall is None or now - self.last_observed_wall > self.stale_after
        return self.last_new_reading_wall is None or now - self.last_new_reading_wall > self.stale_after

    def is_signal_lost(self, now: float) -> bool:
        if self.level not in ("amber", "red"):
            return False
        if self._signal_lost_since is not None:
            return 0 <= (now - self._signal_lost_since) <= SIGNAL_LOST_SECONDS
        if self.last_new_reading_wall is None:
            return False
        silent = now - self.last_new_reading_wall
        return self.stale_after < silent <= self.stale_after + SIGNAL_LOST_SECONDS

    def _disconnect_expired(self, now: float) -> bool:
        return self._signal_lost_since is not None and (now - self._signal_lost_since) > SIGNAL_LOST_SECONDS

    def as_dict(self, now: float) -> dict[str, Any]:
        stale = self.is_stale(now)
        signal_lost = self.is_signal_lost(now)
        expired = self._disconnect_expired(now)
        ref_wall = self.last_new_reading_wall
        if ref_wall is None and not self.sock_reporting:
            ref_wall = self.last_observed_wall
        age = None if ref_wall is None else max(0, int(now - ref_wall))
        return {
            "account_id": self.account_id,
            "account_name": self.account_name,
            "device_serial": self.device_serial,
            "level": self.level if signal_lost else "none" if (stale or expired) else self.level,
            "reason": "signal_lost" if signal_lost else None if (stale or expired) else self.reason,
            "spo2": None if self.spo2 is None else round(self.spo2),
            "heart_rate": None if self.heart_rate is None else round(self.heart_rate),
            "recorded_at": _iso_dt(self.recorded_at),
            "age_seconds": age,
            "stale": stale,
            "signal_lost": signal_lost,
            "sock_reporting": self.sock_reporting,
            "charging": self.charging,
            "warn_threshold": self.warn_threshold,
            "critical_threshold": self.critical_threshold,
        }


@dataclass
class _UserAlerts:
    snoozed_until: float | None = None
    snoozed_level: str | None = None
    snoozed_test_only: bool = False
    snoozed_devices: dict[tuple[int, str], str] = field(default_factory=dict)
    test_level: str | None = None
    test_until: float | None = None
    acknowledged_at: float | None = None
    acknowledged_level: str | None = None
    acknowledged_test_only: bool = False
    acknowledged_devices: dict[tuple[int, str], str] = field(default_factory=dict)
    recovered_at: float | None = None

    def ack_until(self) -> float | None:
        if self.acknowledged_at is None:
            return None
        cap = self.acknowledged_at + ACK_MAX_SECONDS
        if self.recovered_at is None:
            return cap
        return min(self.recovered_at + ACK_GRACE_SECONDS, cap)

    def clear_ack(self) -> None:
        self.acknowledged_at = self.acknowledged_level = self.recovered_at = None
        self.acknowledged_test_only = False
        self.acknowledged_devices.clear()

    def clear_snooze(self) -> None:
        self.snoozed_until = self.snoozed_level = None
        self.snoozed_test_only = False
        self.snoozed_devices.clear()


def _device_levels(devices: list[dict[str, Any]]) -> dict[tuple[int, str], str]:
    return {
        (int(d["account_id"]), str(d["device_serial"])): str(d["level"])
        for d in devices
        if d.get("device_serial") != TEST_SERIAL and d["level"] != "none"
    }


def _device_broke_through(
    devices: list[dict[str, Any]], silenced: dict[tuple[int, str], str]
) -> bool:
    if not silenced:
        return False
    return any(
        _RANK[str(d["level"])] > _RANK[silenced.get((int(d["account_id"]), str(d["device_serial"])), "none")]
        for d in devices
        if d.get("device_serial") != TEST_SERIAL and d["level"] != "none"
    )


class AlertMonitor:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.trackers: dict[tuple[int, str], DeviceAlertTracker] = {}
        self.users: dict[int, _UserAlerts] = {}
        self._awake_counter = 0

    def _user(self, user_id: int) -> _UserAlerts:
        return self.users.setdefault(user_id, _UserAlerts())

    # ---- inputs -------------------------------------------------------------
    def observe(
        self,
        account_id: int,
        account_name: str,
        reading: OwletReading,
        warn: int,
        critical: int,
        now: float,
        *,
        stale_after: float = STALE_SECONDS,
        awake_chime: bool = False,
    ) -> None:
        key = (int(account_id), str(reading.device_serial))
        tracker = self.trackers.get(key)
        if tracker is None:
            tracker = self.trackers[key] = DeviceAlertTracker(int(account_id), str(reading.device_serial))
        tracker.account_name = account_name
        tracker.observe(reading, warn, critical, now, stale_after=stale_after)
        # The oxygen alert state for this sample is final; the awake chime runs
        # afterwards and its failure can never undo or skip it.
        try:
            self._observe_awake(tracker, reading, now, awake_chime is True)
        except Exception:
            logger.exception("Awake event failed for account_id=%s; oxygen alerts unaffected", account_id)

    def _observe_awake(self, tracker: DeviceAlertTracker, reading: OwletReading, now: float, enabled: bool) -> None:
        if not tracker.awake_transition(reading) or not enabled:
            return
        if tracker.awake_event_at is not None and now - tracker.awake_event_at < AWAKE_MIN_INTERVAL_SECONDS:
            return
        self._awake_counter += 1
        tracker.awake_event_id = self._awake_counter
        tracker.awake_event_at = now

    def forget_account(self, account_id: int) -> None:
        """Drop an account's devices once its collector stops, so an alert that
        was active at the time can't linger as a lost signal."""
        for key in [k for k in self.trackers if k[0] == int(account_id)]:
            del self.trackers[key]

    def set_test(self, user_id: int, level: str, seconds: int | None, now: float) -> None:
        user = self._user(user_id)
        if level == "none":
            user.test_level = user.test_until = None
            return
        if level not in ("amber", "red"):
            raise ValueError(f"unknown level {level!r}")
        secs = TEST_DEFAULT_SECONDS if seconds is None else int(seconds)
        secs = max(TEST_MIN_SECONDS, min(TEST_MAX_SECONDS, secs))
        user.test_level = level
        user.test_until = now + secs

    def clear_user_silence(self, user_id: int) -> None:
        """Clear snooze and acknowledge silence when a user has no active monitors left."""
        user = self.users.get(user_id)
        if user is not None:
            user.clear_ack()
            user.clear_snooze()

    def clear_all_silence(self) -> None:
        """Clear ack, snooze, and test alerts for every user (e.g. desktop reset)."""
        for user in self.users.values():
            user.clear_ack()
            user.clear_snooze()
            user.test_level = user.test_until = None

    def snooze(
        self, user_id: int, account_ids: list[int] | None, now: float,
        *, snooze_seconds: int = SNOOZE_SECONDS,
    ) -> float | None:
        secs = clamp_setting_seconds(snooze_seconds, SNOOZE_SECONDS, SNOOZE_MIN_SECONDS, SNOOZE_MAX_SECONDS)
        devices = self._devices(user_id, account_ids, now)
        level = _worst([d["level"] for d in devices])
        if level == "none":
            return None
        real_level = _real_worst(devices)
        user = self._user(user_id)
        self._update_ack(user, level, now, real_level=real_level, devices=devices)
        until = now + secs
        ack_until = user.ack_until()
        if ack_until is not None:
            # A snooze never outlasts the acknowledge it sits under.
            until = min(until, ack_until)
        user.snoozed_until = until
        user.snoozed_level = level
        user.snoozed_test_only = (real_level == "none")
        user.snoozed_devices = _device_levels(devices)
        return user.snoozed_until

    def acknowledge(self, user_id: int, account_ids: list[int] | None, now: float) -> float | None:
        """"I'm checking": silence until the level recovers (+ grace), capped
        at ACK_MAX_SECONDS from now. A worse level still breaks through."""
        devices = self._devices(user_id, account_ids, now)
        level = _worst([d["level"] for d in devices])
        if level == "none":
            return None
        real_level = _real_worst(devices)
        user = self._user(user_id)
        user.acknowledged_at = now
        user.acknowledged_level = level
        user.acknowledged_test_only = (real_level == "none")
        user.acknowledged_devices = _device_levels(devices)
        user.recovered_at = None
        user.clear_snooze()
        return user.ack_until()

    def _update_ack(
        self,
        user: _UserAlerts,
        level: str,
        now: float,
        *,
        real_level: str = "none",
        devices: list[dict[str, Any]] | None = None,
    ) -> None:
        """Apply the acknowledge ending rules for the current level."""
        if user.acknowledged_at is None:
            return
        if user.acknowledged_test_only and real_level != "none":
            user.clear_ack()
            user.clear_snooze()
            return
        if devices is not None and _device_broke_through(devices, user.acknowledged_devices):
            user.clear_ack()
            user.clear_snooze()
            return
        if _RANK[level] > _RANK[user.acknowledged_level or "none"]:
            user.clear_ack()
            user.clear_snooze()
            return
        if level == "none":
            if user.recovered_at is None:
                user.recovered_at = now
        else:
            user.recovered_at = None
        until = user.ack_until()
        if until is None or now >= until:
            user.clear_ack()
            # Nothing may keep the alert quiet past the acknowledge's end.
            user.clear_snooze()

    # ---- outputs ------------------------------------------------------------
    def _test_device(self, user_id: int, now: float) -> dict[str, Any] | None:
        user = self._user(user_id)
        if user.test_level is None or user.test_until is None:
            return None
        if now >= user.test_until:
            user.test_level = user.test_until = None
            return None
        return {
            "account_id": 0,
            "account_name": "Test alert",
            "device_serial": TEST_SERIAL,
            "level": user.test_level,
            "reason": "test",
            "spo2": 84 if user.test_level == "red" else 88,
            "heart_rate": 130,
            "recorded_at": _iso(now),
            "age_seconds": 0,
            "stale": False,
            "signal_lost": False,
            "sock_reporting": True,
            "charging": False,
            "warn_threshold": 90,
            "critical_threshold": 86,
        }

    def _devices(self, user_id: int, account_ids: list[int] | None, now: float) -> list[dict[str, Any]]:
        allowed = None if account_ids is None else {int(a) for a in account_ids}
        devices = [
            tracker.as_dict(now)
            for key, tracker in sorted(self.trackers.items())
            if allowed is None or key[0] in allowed
        ]
        test = self._test_device(user_id, now)
        if test is not None:
            devices.append(test)
        return devices

    def state(
        self, user_id: int, account_ids: list[int] | None, collecting: bool, now: float,
        *, remote_mode: bool = False, snooze_seconds: int = SNOOZE_SECONDS,
    ) -> dict[str, Any]:
        devices = self._devices(user_id, account_ids, now)
        level = _worst([d["level"] for d in devices])
        real_level = _real_worst(devices)
        allowed = None if account_ids is None else {int(a) for a in account_ids}
        awake_ids = [
            t.awake_event_id for key, t in self.trackers.items()
            if t.awake_event_id is not None and (allowed is None or key[0] in allowed)
        ]
        user = self._user(user_id)
        self._update_ack(user, level, now, real_level=real_level, devices=devices)
        acknowledged = user.acknowledged_at is not None
        ack_until = user.ack_until()
        if user.snoozed_until is not None:
            expired = now >= user.snoozed_until
            escalated = _RANK[level] > _RANK[user.snoozed_level or "none"]
            real_broke_test = user.snoozed_test_only and real_level != "none"
            device_broke = _device_broke_through(devices, user.snoozed_devices)
            if expired or escalated or real_broke_test or device_broke or level == "none":
                user.clear_snooze()
        snoozed = user.snoozed_until is not None
        return {
            "generated_at": _iso(now),
            "collecting": bool(collecting),
            "remote_mode": bool(remote_mode),
            "level": level,
            "active_level": "none" if (snoozed or acknowledged) else level,
            "signal_lost": any(d["signal_lost"] for d in devices),
            "snoozed": snoozed,
            "snoozed_until": _iso(user.snoozed_until),
            "snooze_seconds_left": max(0, int(round(user.snoozed_until - now))) if snoozed else 0,
            "snooze_seconds": clamp_setting_seconds(
                snooze_seconds, SNOOZE_SECONDS, SNOOZE_MIN_SECONDS, SNOOZE_MAX_SECONDS
            ),
            "acknowledged": acknowledged,
            "acknowledged_until": _iso(ack_until),
            "ack_seconds_left": max(0, int(round(ack_until - now))) if ack_until is not None else 0,
            "test": user.test_level is not None,
            "devices": devices,
            "awake_event_id": max(awake_ids, default=None),
        }


ALERTS = AlertMonitor()
