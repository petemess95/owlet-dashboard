from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class OwletReading(BaseModel):
    device_serial: str
    recorded_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # Alert deduplication cannot treat a local fallback time as an Owlet sample.
    timestamp_synthesized: bool = Field(default=False, exclude=True)
    # Per-measurement source times for the alert engine. recorded_at is the
    # general row time (the newest of several properties on Smart Sock 2), so a
    # fresh MOVEMENT update must not make an old OXYGEN_LEVEL look current.
    # None means "same as recorded_at" (flattened payloads, test fixtures).
    vitals_recorded_at: datetime | None = Field(default=None, exclude=True)
    vitals_timestamp_synthesized: bool = Field(default=False, exclude=True)
    status_recorded_at: datetime | None = Field(default=None, exclude=True)
    status_timestamp_synthesized: bool = Field(default=False, exclude=True)
    heart_rate: float | None = None
    oxygen_saturation: float | None = None
    battery: float | None = None
    battery_minutes: float | None = None
    movement: float | None = None
    movement_bucket: float | None = None   # Owlet's normalized 0-100 activity level
    oxygen_10_av: float | None = None      # Owlet's 10-reading smoothed SpO2
    signal_strength: float | None = None   # sock<->base BLE signal quality
    charging: bool = False                 # sock docked on the base (chg flag)
    sleep_state: str | None = None
    sock_disconnected: bool = False
    sock_off: bool = False
    # HR/SpO2 are a frozen copy of the last measurement (base off), not live.
    vitals_frozen: bool = False
    skin_temperature: float | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


def _first_present(raw: dict[str, Any], names: tuple[str, ...]) -> Any | None:
    for name in names:
        if name in raw and raw[name] not in (None, ""):
            return raw[name]
    return None


def _to_float(value: Any) -> float | None:
    value = _scalar(value)
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scalar(value: Any) -> Any:
    if isinstance(value, dict) and "value" in value:
        return value.get("value")
    return value


def _to_bool(value: Any) -> bool:
    value = _scalar(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "none", "null", "off"}
    return False


def _plausible(value: float | None, upper: float) -> float | None:
    """None for a non-finite value or one above ``upper`` (Owlet sends 255 as a
    "no reading" sentinel). Zero and below are kept: they mark offline rows."""
    if value is None or not math.isfinite(value) or value > upper:
        return None
    return value


def raw_flag_active(raw: dict[str, Any], *names: str) -> bool:
    return any(_to_bool(raw.get(name)) for name in names)


def raw_alert_mask_has(raw: dict[str, Any], bit: int) -> bool:
    value = _to_float(raw.get("alerts_mask"))
    return value is not None and bool(int(value) & bit)


def _parse_datetime(value: Any) -> tuple[datetime, bool]:
    """Parse an Owlet timestamp into UTC and report whether it had to be synthesized."""
    if value in (None, ""):
        return datetime.now(UTC), True

    if isinstance(value, datetime):
        dt = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return dt, False

    if isinstance(value, int | float) and not isinstance(value, bool):
        if not math.isfinite(value):
            return datetime.now(UTC), True
        ts = float(value)
        if abs(ts) >= 1e11:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=UTC), False
        except (OverflowError, OSError, ValueError):
            return datetime.now(UTC), True

    text = str(value).strip()
    if not text:
        return datetime.now(UTC), True
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC), False
        except ValueError:
            pass

    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return datetime.now(UTC), True
    return (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)), False


def _to_datetime(value: Any) -> datetime:
    return _parse_datetime(value)[0]


_V2_VITALS_TIMESTAMP_KEYS = ("OXYGEN_LEVEL", "HEART_RATE", "MOVEMENT", "SLEEP_STATE")
_V2_STATUS_TIMESTAMP_KEYS = ("CHARGE_STATUS", "BATT_LEVEL", "SOCK_OFF", "SOCK_DISCON_ALRT")
# The charging decision is dated by the dock flag alone: a fresh BATT_LEVEL
# must never make a stale CHARGE_STATUS look fresh.
_V2_CHARGE_TIMESTAMP_KEYS = ("CHARGE_STATUS",)
# Hardware question Q1 (consolidated remediation plan): if Ayla turns out to
# refresh HEART_RATE but not an unchanged OXYGEN_LEVEL, add HEART_RATE here.
_V2_OXYGEN_TIMESTAMP_KEYS = ("OXYGEN_LEVEL",)


def _extract_raw_timestamp(raw: dict[str, Any]) -> Any | None:
    """Extract the Owlet source timestamp from flattened or raw Ayla payloads."""
    top = _first_present(raw, ("last_updated", "lastUpdated", "timestamp", "data_updated_at"))
    if top is not None:
        return top

    rtv = raw.get("REAL_TIME_VITALS")
    if isinstance(rtv, dict) and rtv.get("data_updated_at") not in (None, ""):
        return rtv["data_updated_at"]

    # Smart Sock 2: the row is dated by its oxygen sample, so a MOVEMENT or
    # SLEEP_STATE update upserts the same row instead of counting it again.
    for group in (_V2_OXYGEN_TIMESTAMP_KEYS, _V2_VITALS_TIMESTAMP_KEYS, _V2_STATUS_TIMESTAMP_KEYS):
        candidates: list[Any] = []
        for key in group:
            prop = raw.get(key)
            if isinstance(prop, dict) and prop.get("data_updated_at") not in (None, ""):
                candidates.append(prop["data_updated_at"])
        if candidates:
            parsed: list[datetime] = []
            for cand in candidates:
                dt, synth = _parse_datetime(cand)
                if not synth:
                    parsed.append(dt)
            if parsed:
                return max(parsed)
            return candidates[0]
    return None


def _prop_timestamp(raw: dict[str, Any], keys: tuple[str, ...]) -> tuple[datetime, bool] | None:
    """Newest parseable data_updated_at over the given Ayla properties, or None."""
    parsed: list[datetime] = []
    for key in keys:
        prop = raw.get(key)
        if isinstance(prop, dict) and prop.get("data_updated_at") not in (None, ""):
            dt, synth = _parse_datetime(prop["data_updated_at"])
            if not synth:
                parsed.append(dt)
    return (max(parsed), False) if parsed else None


def newest_status_timestamp(raw: dict[str, Any]) -> datetime | None:
    """Newest trusted data_updated_at over the sock status properties."""
    found = _prop_timestamp(raw, _V2_STATUS_TIMESTAMP_KEYS)
    return found[0] if found else None


def _measurement_timestamps(
    raw: dict[str, Any], recorded_at: datetime, synthesized: bool
) -> tuple[tuple[datetime, bool], tuple[datetime, bool]]:
    """((vitals_at, synthesized), (status_at, synthesized)) for one payload.

    A top-level timestamp or REAL_TIME_VITALS (oxygen, heart rate, movement and
    charge state ship in one JSON) dates everything. Smart Sock 2 dates each
    property separately: the oxygen sample is OXYGEN_LEVEL only (never MOVEMENT
    or SLEEP_STATE), and the charge status is CHARGE_STATUS only.
    Anything else falls back to the row's recorded_at.
    """
    fallback = (recorded_at, synthesized)
    if _first_present(raw, ("last_updated", "lastUpdated", "timestamp", "data_updated_at")) is not None:
        return fallback, fallback
    rtv = raw.get("REAL_TIME_VITALS")
    if isinstance(rtv, dict) and rtv.get("data_updated_at") not in (None, ""):
        return fallback, fallback
    vitals = _prop_timestamp(raw, _V2_OXYGEN_TIMESTAMP_KEYS) or fallback
    status = _prop_timestamp(raw, _V2_CHARGE_TIMESTAMP_KEYS) or fallback
    return vitals, status


def vitals_timestamp(reading: OwletReading) -> tuple[datetime, bool]:
    """(source time of the oxygen sample, synthesized?) for alert freshness."""
    if reading.vitals_recorded_at is not None:
        return reading.vitals_recorded_at, reading.vitals_timestamp_synthesized
    return reading.recorded_at, reading.timestamp_synthesized


def status_timestamp(reading: OwletReading) -> tuple[datetime, bool]:
    """(source time of the charge/sock status, synthesized?)."""
    if reading.status_recorded_at is not None:
        return reading.status_recorded_at, reading.status_timestamp_synthesized
    return reading.recorded_at, reading.timestamp_synthesized


def disconnect_timestamp(reading: OwletReading) -> tuple[datetime, bool]:
    """Date an active disconnect flag by its own property on Smart Sock 2."""
    raw = reading.raw or {}
    active = tuple(key for key in ("SOCK_OFF", "SOCK_DISCON_ALRT") if raw_flag_active(raw, key))
    return _prop_timestamp(raw, active) or (reading.recorded_at, reading.timestamp_synthesized)


def real_time_vitals(raw: dict[str, Any]) -> dict[str, Any]:
    """Decode the REAL_TIME_VITALS value string — the one property whose payload
    carries the actual sensor data. Fallback source for fields pyowletapi
    doesn't flatten, and for rows whose raw was slimmed to just this string."""
    value = _scalar(raw.get("REAL_TIME_VITALS"))
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.startswith("{"):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, dict) else {}
        except ValueError:
            return {}
    return {}


def normalize_reading(raw: dict[str, Any], device_serial: str) -> OwletReading:
    """Normalize pyowletapi / legacy Ayla property dictionaries into one schema."""

    rtv = real_time_vitals(raw)
    def field(*names: str) -> Any | None:
        present = _first_present(raw, names)
        if present is not None:
            return present
        for name in names:
            if name in rtv and rtv[name] not in (None, ""):
                return rtv[name]
        return None

    timestamp = _extract_raw_timestamp(raw)
    recorded_at, timestamp_synthesized = _parse_datetime(timestamp)
    (vitals_at, vitals_synth), (status_at, status_synth) = _measurement_timestamps(
        raw, recorded_at, timestamp_synthesized
    )
    sleep_state = _scalar(field("sleep_state", "SLEEP_STATE", "ss"))
    sock_disconnected = raw_flag_active(raw, "sock_disconnected", "SOCK_DISCON_ALRT") or raw_alert_mask_has(raw, 16)
    sock_off = raw_flag_active(raw, "sock_off", "SOCK_OFF") or raw_alert_mask_has(raw, 64)
    oxygen_10_av = _to_float(field("oxygen_10_av", "oxta"))
    if oxygen_10_av is not None and oxygen_10_av > 100:
        oxygen_10_av = None  # 255 = sentinel for "no smoothed reading yet"

    return OwletReading(
        device_serial=device_serial,
        recorded_at=recorded_at,
        timestamp_synthesized=timestamp_synthesized,
        vitals_recorded_at=vitals_at,
        vitals_timestamp_synthesized=vitals_synth,
        status_recorded_at=status_at,
        status_timestamp_synthesized=status_synth,
        heart_rate=_plausible(_to_float(field("heart_rate", "HEART_RATE", "hr")), 300),
        oxygen_saturation=_plausible(
            _to_float(field("oxygen_saturation", "oxygen_level", "OXYGEN_LEVEL", "ox")), 100
        ),
        battery=_to_float(field("battery", "battery_percentage", "BATT_LEVEL", "bat")),
        battery_minutes=_to_float(field("battery_minutes", "btt", "BATTERY_MINUTES")),
        movement=_to_float(field("movement", "MOVEMENT", "mv", "movement_bucket")),
        movement_bucket=_to_float(field("movement_bucket", "mvb")),
        oxygen_10_av=oxygen_10_av,
        signal_strength=_to_float(field("signal_strength", "BLE_RSSI", "rsi")),
        charging=_to_bool(field("charging", "chg")),
        sleep_state=None if sleep_state is None else str(sleep_state),
        sock_disconnected=sock_disconnected,
        sock_off=sock_off,
        vitals_frozen=raw_flag_active(raw, "vitals_frozen"),
        skin_temperature=_to_float(
            field("skin_temperature", "SKIN_TEMPERATURE", "st")
        ),
        raw=raw,
    )
