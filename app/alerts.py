"""Amber/red oxygen alert engine for the desktop widget and monitor-flash overlay.

The server is the single source of truth for the alert level and the snooze, so
the widget, overlay and tray always agree. Everything here is a pure in-memory
state machine: every method takes ``now`` (epoch seconds) so tests control time.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from app.models import (
    OwletReading,
    disconnect_timestamp,
    raw_flag_active,
    status_timestamp,
    vitals_timestamp,
)
from app.quality import is_offline_reading

ENTER_READINGS = 2     # consecutive distinct readings needed to enter a level
EXIT_READINGS = 2      # consecutive distinct readings needed to leave a level
HYSTERESIS = 1         # to leave a level SpO2 must reach threshold + HYSTERESIS
STALE_SECONDS = 60     # no new reading for this long -> device is stale
SNOOZE_SECONDS = 15
# A device that goes quiet mid-alert warns "signal lost" for this long after it
# turns stale, then releases the oxygen alert.
SIGNAL_LOST_SECONDS = 600
# Per-account overrides (dashboard_preferences) are clamped into these ranges on
# write and again on read, so a bad stored value can never disable an alert.
SNOOZE_MIN_SECONDS = 5
SNOOZE_MAX_SECONDS = 120
STALE_MIN_SECONDS = 30
STALE_MAX_SECONDS = 300
DISCONNECT_SECONDS = 90
DISCONNECT_MIN_SECONDS = 30
DISCONNECT_MAX_SECONDS = 300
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
    """Monotonic seconds, offset to look like epoch seconds at process start.

    Only differences between two values are meaningful: after a wall-clock step
    (time sync, manual change, VM pause) this drifts from ``time.time()``. Never
    compare it with an Owlet timestamp; use the wall clock for that."""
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


def effective_stale_after(preferences: object, interval_seconds: float | int | None) -> int:
    """The account's stale timeout, never shorter than two missed polls plus
    slack, so a slow poll setting can't make every reading look stale."""
    stale = resolve_alert_timing(preferences)[1]
    if interval_seconds is None or interval_seconds <= 0:
        return stale
    return max(stale, int(2 * interval_seconds + 15))


def resolve_disconnect_warning(preferences: object) -> tuple[bool, int]:
    prefs = preferences if isinstance(preferences, dict) else {}
    seconds = clamp_setting_seconds(
        prefs.get("alert_disconnect_seconds"), DISCONNECT_SECONDS,
        DISCONNECT_MIN_SECONDS, DISCONNECT_MAX_SECONDS,
    )
    return prefs.get("alert_disconnect_enabled") is not False, seconds


def _worst(levels: list[str]) -> str:
    return max(levels, key=lambda lvl: _RANK[lvl], default="none")


def _real_worst(devices: list[dict[str, Any]]) -> str:
    return _worst([d["level"] for d in devices if d.get("device_serial") != TEST_SERIAL])


@dataclass
class DeviceAlertTracker:
    """Alert state for one sock.

    Two clock domains are kept apart. ``now`` is monotonic (``monotonic_now()``)
    and every freshness comparison (stale, signal lost, age) uses it alone.
    ``wall_now`` is the wall clock, and is the only thing an Owlet source
    timestamp is ever compared against. A sample's freshness is stored as the
    monotonic receipt time minus its source age at receipt.
    """

    account_id: int
    device_serial: str
    account_name: str = ""
    level: str = "none"
    reason: str | None = None
    spo2: float | None = None
    heart_rate: float | None = None
    # Owlet wall timestamp of the newest oxygen sample seen (display only).
    recorded_at: datetime | None = None
    last_new_reading_mono: float | None = None
    last_observed_mono: float | None = None
    sock_reporting: bool = True
    charging: bool = False
    warn_threshold: int = 90
    critical_threshold: int = 86
    stale_after: float = STALE_SECONDS
    has_reported: bool = False
    disconnect_enabled: bool = True
    disconnect_grace: float = DISCONNECT_SECONDS
    _last_reporting_mono: float | None = field(default=None, repr=False)
    _offline_since: float | None = field(default=None, repr=False)
    _warning_namespace: str = field(default_factory=lambda: uuid4().hex, repr=False)
    _report_sequence: int = field(default=0, repr=False)
    # Consecutive per-sock read failures reported by the poller.
    read_failures: int = 0
    # consecutive-reading streaks
    _amber_in: int = 0
    _red_in: int = 0
    _amber_out: int = 0
    _red_out: int = 0
    _last_sample_key: tuple[Any, ...] | None = field(default=None, repr=False)
    _last_rejected_ts: datetime | None = field(default=None, repr=False)
    _warned_missing_timestamp: bool = field(default=False, repr=False)
    _signal_lost_since: float | None = field(default=None, repr=False)
    # The newest vitals sample (timestamp, or key for untrusted timestamps) at
    # the moment signal loss began; only a later sample ends the signal loss.
    _signal_lost_after_ts: datetime | None = field(default=None, repr=False)
    _signal_lost_after_key: tuple[Any, ...] | None = field(default=None, repr=False)
    # Status timestamp of the newest charging packet seen.
    _last_status_utc: datetime | None = field(default=None, repr=False)
    # Soft awake event (separate from the oxygen alert state above).
    _last_observe_new: bool = field(default=False, repr=False)
    _prev_sleep_state: str | None = field(default=None, repr=False)
    awake_event_id: int | None = None
    awake_event_at: float | None = None

    def _reset_streaks(self) -> None:
        self._amber_in = self._red_in = self._amber_out = self._red_out = 0

    def _start_signal_loss(self, now: float) -> None:
        if self._signal_lost_since is None:
            self._signal_lost_since = now
            self._signal_lost_after_ts = self.recorded_at
            self._signal_lost_after_key = self._last_sample_key

    def _end_signal_loss(self) -> None:
        self._signal_lost_since = None
        self._signal_lost_after_ts = None
        self._signal_lost_after_key = None

    def _escalate_on_flags(self, crit_flag: bool, low_flag: bool) -> None:
        """Owlet's own alarm flags escalate immediately, even on a repeat packet."""
        target = "red" if crit_flag else "amber" if low_flag else "none"
        if _RANK[target] > _RANK[self.level]:
            self.level, self.reason = target, "owlet_flag"

    def _classify_sample(
        self, vitals_key: tuple[Any, ...], rec_utc: datetime, untrusted_ts: bool,
        prev_rec_utc: datetime | None, synthesized: bool,
    ) -> tuple[tuple[Any, ...], bool]:
        """(sample_key, duplicate) for one vitals sample."""
        if untrusted_ts:
            sample_key = vitals_key
            if synthesized and not self._warned_missing_timestamp:
                logger.warning(
                    "Missing Owlet timestamp for account_id=%s device=%s; deduplicating alert samples by vitals and flags",
                    self.account_id, self.device_serial,
                )
                self._warned_missing_timestamp = True
            duplicate = sample_key == self._last_sample_key
            if not duplicate:
                self._last_rejected_ts = None
            return sample_key, duplicate
        sample_key = ("timestamp", rec_utc)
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
        return sample_key, duplicate

    def _accept_sample(
        self, sample_key: tuple[Any, ...], rec_utc: datetime, future_untrusted: bool,
        fresh_mono: float,
    ) -> None:
        self._last_sample_key = sample_key
        if not future_untrusted:
            self.recorded_at = rec_utc
        self.last_new_reading_mono = fresh_mono

    def observe(
        self,
        reading: OwletReading,
        warn: int,
        critical: int,
        now: float,
        *,
        stale_after: float = STALE_SECONDS,
        disconnect_enabled: bool = True,
        disconnect_grace: float = DISCONNECT_SECONDS,
        wall_now: float | None = None,
    ) -> None:
        """Feed one polled packet. ``now`` is monotonic; ``wall_now`` is the wall
        clock used only against Owlet timestamps. Omitting ``wall_now`` asserts
        the two clocks agree (tests); the poller always passes it."""
        wall = now if wall_now is None else wall_now
        # Capture staleness before updating clocks for this poll.
        prev_rec_utc = _to_utc(self.recorded_at) if self.recorded_at is not None else None
        was_stale = (
            self.last_new_reading_mono is not None
            and (now - self.last_new_reading_mono) > self.stale_after
        )
        was_expired = (
            self.last_new_reading_mono is not None
            and (now - self.last_new_reading_mono) > (self.stale_after + SIGNAL_LOST_SECONDS)
        ) or (
            self._signal_lost_since is not None
            and (now - self._signal_lost_since) > SIGNAL_LOST_SECONDS
        )
        self.warn_threshold = warn
        self.critical_threshold = critical
        self.stale_after = stale_after
        self.disconnect_enabled = disconnect_enabled
        self.disconnect_grace = disconnect_grace

        # 1. Count distinct samples once, but always process status/alarm flags:
        # those properties can change without a new vitals timestamp. Freshness
        # is judged on the oxygen sample's own timestamp, never on a newer
        # MOVEMENT or SLEEP_STATE update.
        raw = reading.raw or {}
        crit_flag = raw_flag_active(raw, *CRIT_FLAGS)
        low_flag = raw_flag_active(raw, *LOW_FLAGS)
        vitals_key = ("vitals", reading.oxygen_saturation, reading.heart_rate,
                      crit_flag, low_flag, reading.charging,
                      reading.sock_off, reading.sock_disconnected)
        vit_dt, vit_synth = vitals_timestamp(reading)
        rec_utc = _to_utc(vit_dt)
        rec_ts = rec_utc.timestamp()
        future_untrusted = not vit_synth and rec_ts > wall + FUTURE_TIMESTAMP_SLACK_SECONDS
        untrusted_ts = vit_synth or future_untrusted
        source_stale = not untrusted_ts and (wall - rec_ts) > stale_after
        # Monotonic time at which this sample was taken (receipt minus source age).
        fresh_mono = now if untrusted_ts else now - max(0.0, wall - rec_ts)

        # 2. Charging clears an alert silently, but only on fresh status evidence.
        if reading.charging:
            self._observe_charging(
                reading, now, wall, stale_after, vitals_key, rec_utc, untrusted_ts,
                future_untrusted, vit_synth, source_stale, fresh_mono, prev_rec_utc,
            )
            return

        if source_stale and self._offline_since is None and (reading.sock_off or reading.sock_disconnected):
            flag_dt, flag_synth = disconnect_timestamp(reading)
            flag_utc = _to_utc(flag_dt)
            flag_ts = flag_utc.timestamp()
            if (
                not flag_synth and wall - stale_after <= flag_ts <= wall + FUTURE_TIMESTAMP_SLACK_SECONDS
                and (prev_rec_utc is None or flag_utc >= prev_rec_utc)
                and (self._last_status_utc is None or flag_utc > self._last_status_utc)
            ):
                self._note_offline(now)

        if source_stale:
            # An old packet is not an observation: it changes no level, charging
            # or reporting state, and does not refresh last_observed_mono, so a
            # cached payload goes stale. It may still date the display.
            self._last_observe_new = False
            if prev_rec_utc is None or rec_utc > prev_rec_utc:
                self.recorded_at = rec_utc
            if self.last_new_reading_mono is None or fresh_mono > self.last_new_reading_mono:
                self.last_new_reading_mono = fresh_mono
            if self.level in ("amber", "red"):
                self._start_signal_loss(now)
            else:
                self._red_in = self._amber_in = 0
            return

        sample_key, duplicate = self._classify_sample(
            vitals_key, rec_utc, untrusted_ts, prev_rec_utc, vit_synth
        )
        self._last_observe_new = not duplicate
        self.last_observed_mono = now
        self.heart_rate = reading.heart_rate if reading.heart_rate and reading.heart_rate > 0 else None

        # 3. Unexpected offline/disconnect during an active alert enters
        # signal_lost and preserves the alert level.
        if is_offline_reading(reading) or reading.oxygen_saturation is None:
            self._note_offline(now)
            self.sock_reporting = False
            self.charging = False
            if self.level in ("amber", "red"):
                self._start_signal_loss(now)
                return
            self._end_signal_loss()
            self._reset_streaks()
            return

        # 4. Signal loss ends only on a distinct vitals sample newer than the
        # newest one seen when it began. A replayed pre-disconnect sample keeps
        # the signal lost; Owlet's own alarm flags still escalate.
        if self._signal_lost_since is not None:
            if untrusted_ts:
                beyond = sample_key != self._signal_lost_after_key
            else:
                beyond = self._signal_lost_after_ts is None or rec_utc > _to_utc(self._signal_lost_after_ts)
            if duplicate or not (beyond or was_expired):
                self._last_observe_new = False
                self._escalate_on_flags(crit_flag, low_flag)
                return

        if not duplicate:
            self._accept_sample(sample_key, rec_utc, future_untrusted, fresh_mono)
            self.has_reported = True
            self._last_reporting_mono = fresh_mono
            self._offline_since = None
            self._report_sequence += 1
        self.sock_reporting = True
        self.charging = False
        self._end_signal_loss()

        spo2 = float(reading.oxygen_saturation)
        self.spo2 = spo2

        gap_stale = was_stale or (
            prev_rec_utc is not None
            and not untrusted_ts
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

        # 5. Streaks only advance on distinct readings. Red also counts as amber.
        if not duplicate:
            # Flags qualify immediately and must not count as threshold evidence.
            red_tier = spo2 < critical
            amber_tier = spo2 < warn
            self._red_in = self._red_in + 1 if red_tier else 0
            self._amber_in = self._amber_in + 1 if amber_tier else 0
            self._red_out = self._red_out + 1 if (spo2 >= critical + HYSTERESIS and not crit_flag) else 0
            self._amber_out = self._amber_out + 1 if (spo2 >= warn + HYSTERESIS and not low_flag and not crit_flag) else 0

        # 6. Choose the highest qualifying target; a low flag must never delay red.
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

        # 7. De-escalate. A reading exactly at the threshold holds the level.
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

    def _observe_charging(
        self, reading: OwletReading, now: float, wall: float, stale_after: float,
        vitals_key: tuple[Any, ...], rec_utc: datetime, untrusted_ts: bool,
        future_untrusted: bool, vit_synth: bool, source_stale: bool, fresh_mono: float,
        prev_rec_utc: datetime | None,
    ) -> None:
        """A docked sock clears an alert only on fresh, in-order status evidence:
        a trusted status timestamp that is not stale, newer than any status seen
        before, and not older than the newest oxygen sample. Anything else is
        held like an offline reading (level kept, signal lost)."""
        self._last_observe_new = False
        st_dt, st_synth = status_timestamp(reading)
        st_utc = _to_utc(st_dt)
        st_ts = st_utc.timestamp()
        st_trusted = not st_synth and st_ts <= wall + FUTURE_TIMESTAMP_SLACK_SECONDS
        st_stale = st_trusted and (wall - st_ts) > stale_after
        st_new = st_trusted and (self._last_status_utc is None or st_utc > self._last_status_utc)
        in_order = prev_rec_utc is None or st_utc >= prev_rec_utc
        fresh = st_trusted and not st_stale and st_new and in_order

        if st_stale:
            # Stale charging packet: not an observation (see the stale branch).
            if self.level in ("amber", "red"):
                self._start_signal_loss(now)
            return

        # Charging ends any asleep -> awake pairing (see awake_transition).
        self._last_observe_new = True
        if st_trusted:
            self._last_status_utc = st_utc if st_new else self._last_status_utc
            # Evidence time, not receipt: a repeated cached payload must not keep
            # a docked sock looking current.
            evidence = now - max(0.0, wall - st_ts)
        else:
            evidence = now
        if self.last_observed_mono is None or evidence > self.last_observed_mono:
            self.last_observed_mono = evidence
        self.heart_rate = reading.heart_rate if reading.heart_rate and reading.heart_rate > 0 else None
        self.sock_reporting = False
        if not self.charging or self._offline_since is not None:
            self._report_sequence += 1
        self.charging = True
        self._offline_since = None
        self._last_reporting_mono = None

        if self.level in ("amber", "red") and not fresh:
            self._start_signal_loss(now)
            return

        if not source_stale:
            sample_key, duplicate = self._classify_sample(
                vitals_key, rec_utc, untrusted_ts, prev_rec_utc, vit_synth
            )
            if not duplicate:
                self._accept_sample(sample_key, rec_utc, future_untrusted, fresh_mono)
        self.level = "none"
        self.reason = None
        self._end_signal_loss()
        self._reset_streaks()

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
            return self.last_observed_mono is None or now - self.last_observed_mono > self.stale_after
        return self.last_new_reading_mono is None or now - self.last_new_reading_mono > self.stale_after

    def is_signal_lost(self, now: float) -> bool:
        if self.level not in ("amber", "red"):
            return False
        if self._signal_lost_since is not None:
            return 0 <= (now - self._signal_lost_since) <= SIGNAL_LOST_SECONDS
        if self.last_new_reading_mono is None:
            return False
        silent = now - self.last_new_reading_mono
        return self.stale_after < silent <= self.stale_after + SIGNAL_LOST_SECONDS

    def _disconnect_expired(self, now: float) -> bool:
        return self._signal_lost_since is not None and (now - self._signal_lost_since) > SIGNAL_LOST_SECONDS

    def _note_offline(self, now: float) -> None:
        if self._offline_since is not None:
            return
        self._offline_since = now
        if self._last_reporting_mono is not None:
            silent_since = self._last_reporting_mono + self.stale_after
            if now - silent_since >= self.disconnect_grace:
                # An existing silence warning survives a later explicit flag.
                self._offline_since = silent_since

    def as_dict(self, now: float, *, suppress_disconnect: bool = False) -> dict[str, Any]:
        stale = self.is_stale(now)
        signal_lost = self.is_signal_lost(now)
        expired = self._disconnect_expired(now)
        level = self.level if signal_lost or not (stale or expired) else "none"
        reason = "signal_lost" if signal_lost else self.reason if level != "none" else None
        quiet_since = self._offline_since
        if quiet_since is None and self._last_reporting_mono is not None:
            quiet_since = self._last_reporting_mono + self.stale_after
        disconnected = (
            self.disconnect_enabled and not suppress_disconnect and self.has_reported
            and (not self.charging or self._offline_since is not None) and level == "none"
            and quiet_since is not None and now - quiet_since >= self.disconnect_grace
        )
        ref = self.last_new_reading_mono
        if ref is None and not self.sock_reporting:
            ref = self.last_observed_mono
        age = None if ref is None else max(0, int(now - ref))
        return {
            "account_id": self.account_id,
            "account_name": self.account_name,
            "device_serial": self.device_serial,
            "level": "amber" if disconnected else level,
            "reason": "disconnected" if disconnected else reason,
            "spo2": None if self.spo2 is None else round(self.spo2),
            "heart_rate": None if self.heart_rate is None else round(self.heart_rate),
            "recorded_at": _iso_dt(self.recorded_at),
            "age_seconds": age,
            "stale": stale,
            "signal_lost": signal_lost,
            "disconnected": disconnected,
            "disconnect_id": f"{self._warning_namespace}:{self._report_sequence}" if disconnected else None,
            "sock_reporting": self.sock_reporting,
            "charging": self.charging and not disconnected,
            "warn_threshold": self.warn_threshold,
            "critical_threshold": self.critical_threshold,
            "read_failures": self.read_failures,
        }


@dataclass(frozen=True)
class DisconnectScope:
    account_id: int
    device_serial: str
    disconnect_id: str


def _disconnect_scope(device: dict[str, Any]) -> DisconnectScope:
    return DisconnectScope(device["account_id"], device["device_serial"], device["disconnect_id"])


@dataclass(frozen=True)
class _DisconnectSilence:
    until: float
    acknowledged: bool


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
    disconnect_silences: dict[DisconnectScope, _DisconnectSilence] = field(default_factory=dict)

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
        if d.get("device_serial") != TEST_SERIAL and d["level"] != "none" and not d["disconnected"]
    }


def _device_broke_through(
    devices: list[dict[str, Any]], silenced: dict[tuple[int, str], str]
) -> bool:
    if not silenced:
        return False
    return any(
        _RANK[level] > _RANK[silenced.get(key, "none")]
        for key, level in _device_levels(devices).items()
    )


class AlertMonitor:
    def __init__(self, collector_health: Callable[[int], tuple[str, int]] | None = None) -> None:
        self.trackers: dict[tuple[int, str], DeviceAlertTracker] = {}
        self.users: dict[int, _UserAlerts] = {}
        self._collector_health = collector_health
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
        disconnect_enabled: bool = True,
        disconnect_grace: float = DISCONNECT_SECONDS,
        awake_chime: bool = False,
        wall_now: float | None = None,
    ) -> None:
        key = (int(account_id), str(reading.device_serial))
        tracker = self.trackers.get(key)
        if tracker is None:
            tracker = self.trackers[key] = DeviceAlertTracker(int(account_id), str(reading.device_serial))
        tracker.account_name = account_name
        tracker.observe(
            reading, warn, critical, now, stale_after=stale_after, wall_now=wall_now,
            disconnect_enabled=disconnect_enabled, disconnect_grace=disconnect_grace,
        )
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

    def expect_devices(self, account_id: int, account_name: str, serials: list[str]) -> None:
        """Register every sock discovered on an account. A sock that has never
        produced a reading gets a placeholder tracker, which reports stale with
        no age, so one healthy sock can't hide a second that never reported."""
        for serial in serials:
            key = (int(account_id), str(serial))
            if key not in self.trackers:
                self.trackers[key] = DeviceAlertTracker(int(account_id), str(serial), account_name=account_name)

    def forget_device(self, account_id: int, serial: str) -> None:
        """Drop one sock that discovery no longer finds on the account."""
        self.trackers.pop((int(account_id), str(serial)), None)

    def set_read_failures(self, account_id: int, serial: str, failures: int) -> None:
        tracker = self.trackers.get((int(account_id), str(serial)))
        if tracker is not None:
            tracker.read_failures = max(0, int(failures))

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
            user.disconnect_silences.clear()

    def clear_all_silence(self) -> None:
        """Clear ack, snooze, and test alerts for every user (e.g. desktop reset)."""
        for user in self.users.values():
            user.clear_ack()
            user.clear_snooze()
            user.disconnect_silences.clear()
            user.test_level = user.test_until = None

    def snooze(
        self, user_id: int, account_ids: list[int] | None, now: float,
        *, snooze_seconds: int = SNOOZE_SECONDS, disconnect: DisconnectScope | None = None,
    ) -> float | None:
        secs = clamp_setting_seconds(snooze_seconds, SNOOZE_SECONDS, SNOOZE_MIN_SECONDS, SNOOZE_MAX_SECONDS)
        devices = self._devices(user_id, account_ids, now)
        if disconnect is not None:
            return self._silence_disconnect(user_id, devices, disconnect, now + secs, acknowledged=False)
        devices = [d for d in devices if not d["disconnected"]]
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

    def acknowledge(
        self, user_id: int, account_ids: list[int] | None, now: float,
        *, disconnect: DisconnectScope | None = None,
    ) -> float | None:
        """"I'm checking": silence until the level recovers (+ grace), capped
        at ACK_MAX_SECONDS from now. A worse level still breaks through."""
        devices = self._devices(user_id, account_ids, now)
        if disconnect is not None:
            return self._silence_disconnect(
                user_id, devices, disconnect, now + ACK_MAX_SECONDS, acknowledged=True,
            )
        devices = [d for d in devices if not d["disconnected"]]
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

    def _silence_disconnect(
        self, user_id: int, devices: list[dict[str, Any]], scope: DisconnectScope,
        until: float, *, acknowledged: bool,
    ) -> float | None:
        # Warning silences follow the outage identity. They never enter the
        # oxygen acknowledgement or snooze state.
        if not any(d["disconnected"] and scope == _disconnect_scope(d) for d in devices):
            return None
        user = self._user(user_id)
        previous = user.disconnect_silences.get(scope)
        if not acknowledged and previous is not None and previous.acknowledged and previous.until > until:
            return previous.until
        user.disconnect_silences[scope] = _DisconnectSilence(until, acknowledged)
        return until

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
        until = user.ack_until()
        if until is not None and now >= until:
            user.clear_ack()
            user.clear_snooze()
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
            "disconnected": False,
            "disconnect_id": None,
            "sock_reporting": True,
            "charging": False,
            "warn_threshold": 90,
            "critical_threshold": 86,
        }

    def _devices(self, user_id: int, account_ids: list[int] | None, now: float) -> list[dict[str, Any]]:
        allowed = None if account_ids is None else {int(a) for a in account_ids}
        devices = []
        for (account_id, _), tracker in sorted(self.trackers.items()):
            if allowed is not None and account_id not in allowed:
                continue
            status, failures = self._collector_health(account_id) if self._collector_health else ("ok", 0)
            device = tracker.as_dict(now, suppress_disconnect=(
                status in ("starting", "retrying", "needs_signin") or failures > 0 or tracker.read_failures > 0
            ))
            device["collector_status"] = status
            devices.append(device)
        test = self._test_device(user_id, now)
        if test is not None:
            devices.append(test)
        return devices

    def state(
        self, user_id: int, account_ids: list[int] | None, collecting: bool, now: float,
        *, snooze_seconds: int = SNOOZE_SECONDS, supports_disconnect: bool = True,
    ) -> dict[str, Any]:
        devices = self._devices(user_id, account_ids, now)
        # Only oxygen alerts drive oxygen silence and its recovery deadline,
        # even when a legacy and an updated client poll for the same user.
        o2_devices = [d for d in devices if not d["disconnected"]]
        o2_level = _worst([d["level"] for d in o2_devices])
        real_level = _real_worst(o2_devices)
        allowed = None if account_ids is None else {int(a) for a in account_ids}
        awake_ids = [
            t.awake_event_id for key, t in self.trackers.items()
            if t.awake_event_id is not None and (allowed is None or key[0] in allowed)
        ]
        user = self._user(user_id)
        self._update_ack(user, o2_level, now, real_level=real_level, devices=o2_devices)
        acknowledged = user.acknowledged_at is not None
        ack_until = user.ack_until()
        if user.snoozed_until is not None:
            expired = now >= user.snoozed_until
            escalated = _RANK[o2_level] > _RANK[user.snoozed_level or "none"]
            real_broke_test = user.snoozed_test_only and real_level != "none"
            device_broke = _device_broke_through(o2_devices, user.snoozed_devices)
            if expired or escalated or real_broke_test or device_broke or o2_level == "none":
                user.clear_snooze()
        snooze_until = user.snoozed_until
        user.disconnect_silences = {
            scope: silence for scope, silence in user.disconnect_silences.items() if silence.until > now
        }
        for d in devices:
            if not d["disconnected"]:
                continue
            if not supports_disconnect:
                d.update(level="none", reason=None, disconnected=False, disconnect_id=None)
            else:
                silence = user.disconnect_silences.get(_disconnect_scope(d))
                d["disconnect_silenced"] = silence is not None

        level = _worst([d["level"] for d in devices])
        global_silence = snooze_until is not None or acknowledged
        active_level = "none" if global_silence else _worst([
            d["level"] for d in devices if not d.get("disconnect_silenced")
        ])
        if not global_silence and level == "amber" and active_level == "none":
            # All visible warnings were silenced individually. Report when the
            # first one will reappear.
            first = min(
                (user.disconnect_silences[_disconnect_scope(d)] for d in devices if d["disconnected"]),
                key=lambda silence: silence.until,
            )
            if first.acknowledged:
                acknowledged, ack_until = True, first.until
            else:
                snooze_until = first.until
        snoozed = snooze_until is not None
        # generated_at / snoozed_until / acknowledged_until are monotonic-derived
        # (epoch-like, see monotonic_now) and can drift after a wall-clock step.
        # Clients must time silences with the *_seconds_left fields.
        return {
            "generated_at": _iso(now),
            "collecting": bool(collecting),
            "level": level,
            "active_level": active_level,
            "signal_lost": any(d["signal_lost"] for d in devices),
            "disconnected": any(d["disconnected"] for d in devices),
            "snoozed": snoozed,
            "snoozed_until": _iso(snooze_until),
            "snooze_seconds_left": max(0, int(round(snooze_until - now))) if snooze_until is not None else 0,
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
