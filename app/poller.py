from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.alerts import (
    CRIT_FLAGS,
    FUTURE_TIMESTAMP_SLACK_SECONDS,
    LOW_FLAGS,
    AlertMonitor,
    _to_utc,
    effective_stale_after,
    monotonic_now,
    resolve_disconnect_warning,
)
from app.analytics import duration_cap, iter_device_intervals, resolve_o2_thresholds
from app.models import OwletReading, raw_flag_active, vitals_timestamp
from app.owlet_client import (
    OwletClient,
    PollResult,
    is_auth_error,
    is_credential_error,
    is_rate_limited,
)
from app.quality import FrozenVitalsDetector, is_offline_reading
from app.store import ReadingStore

logger = logging.getLogger(__name__)

CONNECT_RETRY_MAX_SECONDS = 60    # network-type failures: come back fast
SIGNIN_RETRY_MAX_SECONDS = 1800   # Owlet rejected the login: don't hammer it (lockout risk)
RETRYING_AFTER_FAILURES = 3       # one blip shouldn't flip the status
REDISCOVER_AFTER_FAILURES = 5     # persistent read failures -> re-run connect() to re-find socks
SIGNIN_AFTER_FAILURES = 3         # login failures in a row before "sign-in needed"
# Owlet's sign-in said "too many attempts": retrying a password sign-in now
# only extends the lockout, so hold off re-authenticating for this long.
RATE_LIMIT_BACKOFF_SECONDS = SIGNIN_RETRY_MAX_SECONDS
CUSTOM_ALERT_MIN_INTERVAL_SECONDS = 600

ReadOnce = Callable[[], Awaitable[PollResult]]
ConnectOnce = Callable[[], Awaitable[None]]
ReauthOnce = Callable[[], Awaitable[bool]]
TokenSnapshot = Callable[[], dict[str, Any]]


@dataclass
class _LowO2Watch:
    last_o2: float | None = None
    pending: bool = False  # crossed below, not yet notified
    last_alert_at: float = float("-inf")


def _account_tz(prefs: dict[str, Any]) -> tzinfo:
    """The family's local time: an explicit IANA zone wins (DST-proof); else
    the browser-synced UTC offset; else UTC."""
    name = prefs.get("timezone")
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (KeyError, ValueError, ZoneInfoNotFoundError):
            pass
    offset = prefs.get("tz_offset_minutes")
    if isinstance(offset, (int, float)):
        return timezone(timedelta(minutes=int(offset)))
    return UTC


def _parse_clock(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str) or ":" not in value:
        return None
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
    except ValueError:
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def _day_start_local(now_local: datetime, prefs: dict[str, Any]) -> datetime:
    """The day begins when the night ends (default 7 AM local)."""
    night_end = _parse_clock(prefs.get("night_end")) or (7, 0)
    start = now_local.replace(hour=night_end[0], minute=night_end[1], second=0, microsecond=0)
    if start > now_local:
        start -= timedelta(days=1)
    return start


def _fmt_duration(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def _fmt_clock(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'PM' if moment.hour >= 12 else 'AM'}"


class Poller:
    def __init__(
        self,
        store: ReadingStore,
        read_once: ReadOnce,
        interval_seconds: int = 30,
        account_id: int | None = None,
        token_snapshot: TokenSnapshot | None = None,
        connect: ConnectOnce | None = None,
        reauth: ReauthOnce | None = None,
        *,
        alert_monitor: AlertMonitor,
        discovered_serials: Callable[[], list[str]] | None = None,
    ):
        self.store = store
        self.alert_monitor = alert_monitor
        # Connecting happens inside the poll loop, so a failed start (no
        # network yet, Owlet outage) is retried instead of leaving no poller.
        self.connect = connect
        self.reauth = reauth
        self._connected = connect is None
        self.consecutive_failures = 0
        self.account_read_failures = 0
        self.has_succeeded = False
        self.needs_signin = False
        self._auth_failures = 0
        self._signin_reported = False
        self._reauth_blocked_until = float("-inf")  # self._clock() domain
        # Per-sock health: consecutive read failures, every sock discovery
        # found, and database write faults keyed by serial.
        self._sock_failures: dict[str, int] = {}
        self.expected_serials: set[str] = set()
        self._recording_faults: dict[str, str] = {}
        self._discovered_serials = discovered_serials
        self.read_once = read_once
        self.interval_seconds = interval_seconds
        self.account_id = account_id
        self.token_snapshot = token_snapshot
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._low_o2: dict[str, _LowO2Watch] = {}
        self._clock = time.monotonic
        self._wall_clock: Callable[[], float] = time.time
        self._last_readiness_key: str | None = None
        self._last_stored_key: dict[str, tuple[Any, ...]] = {}
        self._frozen = FrozenVitalsDetector()
        # Last alert settings read from the account row (see _feed_alerts).
        self._alert_prefs: dict[str, Any] = {}
        self._alert_name = "Owlet account"

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="owlet-poller")

    async def stop(self, *, drain_timeout: float = 4.0) -> None:
        """Stop collecting. Bounded so it can't hang a request: if the poll loop
        is mid-flight on a slow/flaky Owlet call, cancellation may not land until
        that call returns, so we wait only briefly for a clean unwind and then
        move on. The task is already cancelled and its account disconnected, so
        it does nothing further even if it outlives this await."""
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=drain_timeout)
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                if not self._task.cancelled():
                    raise
        if self.account_id is not None:
            self.alert_monitor.forget_account(self.account_id)

    @property
    def recording_fault(self) -> bool:
        return bool(self._recording_faults)

    @property
    def recording_error(self) -> str | None:
        return next(iter(self._recording_faults.values()), None)

    def _rate_limited(self) -> bool:
        return self._clock() < self._reauth_blocked_until

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def status(self) -> str:
        """"ok" | "starting" | "retrying" | "needs_signin" for /api/alert-state."""
        if self._task is not None and not self.is_running:
            return "retrying"
        if self.needs_signin:
            return "needs_signin"
        if self.consecutive_failures >= RETRYING_AFTER_FAILURES:
            return "retrying"
        if not self.has_succeeded:
            return "starting"
        return "ok"

    def _retry_delay(self) -> float:
        base = max(self.interval_seconds, 5)
        if self._rate_limited():
            return SIGNIN_RETRY_MAX_SECONDS
        cap = SIGNIN_RETRY_MAX_SECONDS if self.needs_signin else CONNECT_RETRY_MAX_SECONDS
        return min(cap, base * 2 ** min(max(self.consecutive_failures - 1, 0), 6))

    async def _poll_once(self) -> None:
        result = await self.read_once()
        readings, failures, expected = result.readings, result.failures, result.expected
        if expected:
            self._sync_expected(expected)
        rediscover = self._track_sock_failures(failures)
        for reading in readings:
            try:
                await self._process_reading(reading)
            except Exception:
                logger.exception("Could not process reading serial=%s", reading.device_serial)
            serial = str(reading.device_serial)
            self._sock_failures[serial] = 0
            if self.account_id is not None:
                self.alert_monitor.set_read_failures(self.account_id, serial, 0)
        await self._on_success()
        if rediscover:
            await self._rediscover_failed_socks(failures)

    def _sync_expected(self, serials: list[str]) -> None:
        """Record every sock discovery found and give never-seen socks a
        placeholder in the alert engine (it reports stale until it reads)."""
        new = {str(s) for s in serials}
        for serial in sorted(self.expected_serials - new):
            logger.info(
                "Owlet sock serial=%s is no longer on account_id=%s; dropping it",
                serial, self.account_id,
            )
            self._sock_failures.pop(serial, None)
            self._recording_faults.pop(serial, None)
            if self.account_id is not None:
                self.alert_monitor.forget_device(self.account_id, serial)
        self.expected_serials = new
        if self.account_id is not None and not self._stop.is_set():
            self.alert_monitor.expect_devices(self.account_id, self._alert_name, sorted(new))

    def _sync_discovered_serials(self) -> None:
        if self._discovered_serials is not None:
            serials = self._discovered_serials()
            if serials:
                self._sync_expected(serials)

    def _track_sock_failures(self, failures: dict[str, Exception]) -> bool:
        """One healthy sock must not hide another's failure: count failures per
        serial and re-run discovery every REDISCOVER_AFTER_FAILURES in a row.
        Rediscovery runs inline and a failure there is only logged, so the
        healthy socks keep being read and alerted on."""
        rediscover = False
        for serial in failures:
            count = self._sock_failures.get(serial, 0) + 1
            self._sock_failures[serial] = count
            if self.account_id is not None:
                self.alert_monitor.set_read_failures(self.account_id, serial, count)
            if count % REDISCOVER_AFTER_FAILURES == 0:
                rediscover = True
        return rediscover

    async def _rediscover_failed_socks(self, failures: dict[str, Exception]) -> None:
        if self.connect is None or self._stop.is_set():
            return
        logger.warning(
            "Owlet sock(s) %s failed %d+ reads in a row for account_id=%s; rediscovering devices",
            ", ".join(sorted(failures)), REDISCOVER_AFTER_FAILURES, self.account_id,
        )
        try:
            await self.connect()
            self._sync_discovered_serials()
        except Exception:
            logger.warning(
                "Device rediscovery failed for account_id=%s; healthy socks keep polling",
                self.account_id, exc_info=True,
            )

    async def _process_reading(self, reading: OwletReading) -> None:
        reading = self._frozen.mark(reading)
        # Alerts first: a failing database write (disk full, locked
        # file) must never keep a low reading from the alert engine.
        await self._feed_alerts(reading)
        now_wall = self._wall_clock()
        vit_dt, vit_synth = vitals_timestamp(reading)
        for stamp, synthesized in ((reading.recorded_at, reading.timestamp_synthesized), (vit_dt, vit_synth)):
            stamp_utc = _to_utc(stamp)
            if not synthesized and stamp_utc.timestamp() > now_wall + FUTURE_TIMESTAMP_SLACK_SECONDS:
                logger.warning(
                    "Skipping future-dated Owlet reading serial=%s recorded_at=%s",
                    reading.device_serial,
                    stamp_utc.isoformat(),
                )
                return
        sig: tuple[Any, ...] | None = None
        if reading.timestamp_synthesized:
            raw = reading.raw or {}
            sig = (
                reading.oxygen_saturation,
                reading.heart_rate,
                reading.battery,
                reading.movement,
                reading.sleep_state,
                reading.charging,
                reading.sock_off,
                reading.sock_disconnected,
                reading.vitals_frozen,
                raw_flag_active(raw, *CRIT_FLAGS),
                raw_flag_active(raw, *LOW_FLAGS),
            )
            if self._last_stored_key.get(reading.device_serial) == sig:
                return
        try:
            await self.store.insert_reading(reading, account_id=self.account_id)
        except Exception as exc:
            self._recording_faults[str(reading.device_serial)] = str(exc) or type(exc).__name__
            raise
        if sig is not None:
            self._last_stored_key[reading.device_serial] = sig
        else:
            self._last_stored_key.pop(reading.device_serial, None)
        # Only this sock's fault clears; another sock's failing writes stay flagged.
        self._recording_faults.pop(str(reading.device_serial), None)
        await self._check_custom_alert(reading)
        logger.info(
            "stored owlet reading serial=%s hr=%s spo2=%s",
            reading.device_serial,
            reading.heart_rate,
            reading.oxygen_saturation,
        )

    async def _on_success(self) -> None:
        self.consecutive_failures = 0
        self.account_read_failures = 0
        self.has_succeeded = True
        self.needs_signin = False
        self._auth_failures = 0
        self._signin_reported = False
        try:
            await self._persist_tokens()  # also writes status="active"
        except Exception:
            logger.exception("Could not save Owlet tokens for account_id=%s", self.account_id)

    async def _on_failure(self, exc: Exception) -> None:
        """Only a credential rejection (the read's own error, or the one a
        re-auth attempt raised) counts toward "sign-in needed". A transient
        sign-in failure (outage, rate limit, HTML error page) is an ordinary
        failure: it retries and can trigger rediscovery."""
        self.consecutive_failures += 1
        self.account_read_failures += 1
        if is_auth_error(exc):
            if is_rate_limited(exc):
                self._note_rate_limit()
                logger.warning("Owlet sign-in is rate-limited for account_id=%s; backing off", self.account_id)
                return
            if self._rate_limited():
                # Still inside an Owlet lockout: no re-auth, and nothing counts
                # toward "sign-in needed" until it has passed.
                return
            credential = is_credential_error(exc)
            if self.reauth is not None:
                try:
                    if await self.reauth():
                        logger.info("Re-authenticated Owlet session for account_id=%s", self.account_id)
                        self.consecutive_failures = 0
                        self._auth_failures = 0
                        self.needs_signin = False
                        self._signin_reported = False
                        self._connected = True
                        return
                except Exception as reauth_exc:
                    logger.warning(
                        "Owlet re-authentication failed for account_id=%s",
                        self.account_id,
                        exc_info=True,
                    )
                    if is_rate_limited(reauth_exc):
                        self._note_rate_limit()
                        return
                    # A fresh password sign-in has the final word on the credentials.
                    credential = is_credential_error(reauth_exc)
            if credential:
                self._auth_failures += 1
                logger.warning(
                    "Owlet rejected the sign-in for account_id=%s (%d in a row)",
                    self.account_id,
                    self._auth_failures,
                )
                if self._auth_failures >= SIGNIN_AFTER_FAILURES:
                    self.needs_signin = True
                    await self._report_signin_needed()
                return
            logger.warning("Transient Owlet sign-in failure for account_id=%s; will retry", self.account_id)
        else:
            self._auth_failures = 0
        if (
            self._connected
            and self.connect is not None
            and self.consecutive_failures >= REDISCOVER_AFTER_FAILURES
        ):
            logger.warning(
                "Owlet poll failed %d times in a row for account_id=%s; will rediscover devices",
                self.consecutive_failures,
                self.account_id,
            )
            self._connected = False
        logger.error("Owlet poll failed; will retry", exc_info=exc)

    def _note_rate_limit(self) -> None:
        self._reauth_blocked_until = self._clock() + RATE_LIMIT_BACKOFF_SECONDS

    async def _report_signin_needed(self) -> None:
        if self._signin_reported or self.account_id is None:
            return
        self._signin_reported = True
        try:
            await self.store.update_account_status(self.account_id, "needs_reauth")
            await self.store.insert_custom_notification(
                account_id=self.account_id,
                device_serial="owlet-account",
                recorded_at=datetime.now(UTC),
                event_type="owlet_signin_needed",
                severity="critical",
                title="Owlet sign-in needed",
                message=(
                    "The dashboard can't sign in to Owlet. Readings and alerts are paused "
                    "until you link this account again in Settings."
                ),
            )
        except Exception:
            logger.exception(
                "Could not record the sign-in problem for account_id=%s", self.account_id
            )

    async def _run(self) -> None:
        while not self._stop.is_set():
            delay: float = self.interval_seconds
            was_connected = self._connected
            try:
                if not self._connected:
                    await self.connect()  # type: ignore[misc]
                    self._connected = True
                    self._sync_discovered_serials()
                await self._poll_once()
            except Exception as exc:
                await self._on_failure(exc)
                # A failed read while connected keeps the normal interval (a
                # blip mustn't slow alert recovery); only connect and sign-in
                # failures back off.
                if not was_connected or self.needs_signin or self._rate_limited():
                    delay = self._retry_delay()
            try:
                # The evening readiness report should still fire when the sock
                # is offline — it summarizes the day, not the current reading.
                await self._maybe_send_readiness()
            except Exception:
                logger.exception("Readiness report failed; will retry")
            await asyncio.sleep(delay)

    async def _feed_alerts(self, reading: OwletReading) -> None:
        """Feed the amber/red monitor-flash alert engine. Isolated so an alert
        bug can never break data collection."""
        # A poll still in flight when stop() ran must not re-add the device.
        if self.account_id is None or self._stop.is_set():
            return
        try:
            # The account row only supplies settings. If it can't be read, keep
            # alerting on the last settings seen (the defaults before any).
            try:
                account = await self.store.get_account(self.account_id)
                raw_prefs = account.get("dashboard_preferences")
                self._alert_prefs = raw_prefs if isinstance(raw_prefs, dict) else {}
                self._alert_name = str(
                    account.get("display_name") or account.get("email") or "Owlet account"
                )
            except Exception:
                logger.exception("Could not read alert settings; using the last known ones")
            prefs = self._alert_prefs
            name = self._alert_name
            warn, critical = resolve_o2_thresholds(prefs)
            # A slow poll interval mustn't make every device look stale.
            stale_after = effective_stale_after(prefs, self.interval_seconds)
            disconnect_enabled, disconnect_grace = resolve_disconnect_warning(prefs)
            if self._stop.is_set():
                return
            # Freshness is monotonic; Owlet timestamps are compared only with
            # the wall clock, so a wall-clock step can't silence alerts.
            self.alert_monitor.observe(
                self.account_id, name, reading, warn, critical, monotonic_now(),
                stale_after=stale_after,
                disconnect_enabled=disconnect_enabled,
                disconnect_grace=disconnect_grace,
                awake_chime=prefs.get("awake_chime") is True,
                wall_now=self._wall_clock(),
            )
        except Exception:
            logger.exception("Alert engine failed; collection continues")

    async def _check_custom_alert(self, reading: OwletReading) -> None:
        """User-configurable low-O2 alert: crossing below the account's chosen
        threshold writes a critical notification row, which the shell then
        surfaces as a bell item, badge, toast, and system notification."""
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
        stale_after = effective_stale_after(prefs, self.interval_seconds)
        vit_dt, vit_synth = vitals_timestamp(reading)
        if not vit_synth and (self._wall_clock() - _to_utc(vit_dt).timestamp()) > stale_after:
            watch.last_o2 = None
            watch.pending = False
            return
        threshold = prefs.get("o2_alert_threshold")
        if not isinstance(threshold, (int, float)) or threshold <= 0:
            watch.pending = False
            return
        if value >= threshold:
            watch.pending = False  # episode over
            return
        if previous is None or previous >= threshold:
            watch.pending = True  # a new crossing
        if not watch.pending:
            return  # already notified for this episode
        now = self._clock()
        if now - watch.last_alert_at < CUSTOM_ALERT_MIN_INTERVAL_SECONDS:
            # Keep the dip pending until the rate-limit window passes.
            return
        watch.pending = False
        watch.last_alert_at = now
        await self.store.insert_custom_notification(
            account_id=self.account_id,
            device_serial=reading.device_serial,
            recorded_at=reading.recorded_at,
            event_type="custom_low_oxygen",
            severity="critical",
            title=f"O2 dipped to {value:.0f}%",
            message=f"Below your {int(threshold)}% alert level.",
            heart_rate=reading.heart_rate,
            oxygen_saturation=value,
        )

    async def _maybe_send_readiness(self) -> None:
        """Evening prep report: at the user's chosen local time, summarize the
        day so far (awake time, naps, feeds) into an info notification. The
        recorded_at is the scheduled moment itself, so the unique notification
        index dedupes across poll ticks and restarts."""
        if self.account_id is None:
            return
        try:
            account = await self.store.get_account(self.account_id)
        except KeyError:
            return
        prefs = account.get("dashboard_preferences") or {}
        report_time = _parse_clock(prefs.get("readiness_report_time"))
        if report_time is None:
            return
        now_local = datetime.now(_account_tz(prefs))
        fire_local = now_local.replace(
            hour=report_time[0], minute=report_time[1], second=0, microsecond=0
        )
        # Not due yet, or so overdue (collector was down all evening) that a
        # "tonight's prep" ping would land mid-night and just be noise.
        if now_local < fire_local or now_local - fire_local > timedelta(hours=2):
            return
        fire_key = fire_local.astimezone(UTC).isoformat()
        if self._last_readiness_key == fire_key:
            return
        self._last_readiness_key = fire_key
        day_start = _day_start_local(now_local, prefs)
        title, message, device_serial = await self._readiness_summary(day_start, now_local)
        await self.store.insert_custom_notification(
            account_id=self.account_id,
            device_serial=device_serial,
            recorded_at=fire_key,
            event_type="night_readiness",
            severity="info",
            title=title,
            message=message,
        )

    async def _readiness_summary(
        self, day_start: datetime, now_local: datetime
    ) -> tuple[str, str, str]:
        span_hours = max(1, int((now_local - day_start).total_seconds() // 3600) + 2)
        rows = await self.store.get_analysis_readings(
            hours=span_hours, account_ids=[self.account_id]
        )
        rows = [r for r in rows if r.recorded_at >= day_start]
        rows.sort(key=lambda r: r.recorded_at)
        device_serial = rows[-1].device_serial if rows else "readiness"
        # One summary per sock: two socks polled side by side must not have
        # their awake time and naps counted together.
        per_device = _readiness_by_device(rows, duration_cap(self.interval_seconds))
        feeds = [
            e
            for e in await self.store.get_care_events(
                hours=span_hours, account_ids=[self.account_id]
            )
            if e.get("kind") == "Feeding"
            and datetime.fromisoformat(str(e["at"])) >= day_start
        ]
        tz = now_local.tzinfo
        parts = []
        if len(per_device) > 1:
            for serial, (awake_s, naps) in per_device.items():
                parts.append(f"{serial}: {_fmt_duration(awake_s)} awake; {_naps_text(naps, tz)}")
            awake_title = ", ".join(
                f"{_fmt_duration(awake_s)} ({serial})" for serial, (awake_s, _) in per_device.items()
            )
            title = f"Tonight's prep — awake today: {awake_title}"
        else:
            awake_s, naps = next(iter(per_device.values()), (0.0, []))
            parts.append(_naps_text(naps, tz))
            title = f"Tonight's prep — {_fmt_duration(awake_s)} awake today"
        if feeds:
            last_feed = max(
                datetime.fromisoformat(str(e["at"])) for e in feeds
            ).astimezone(tz)
            total_ml = sum(e.get("amount_ml") or 0 for e in feeds)
            total_nursed = sum(e.get("duration_min") or 0 for e in feeds)
            amounts = []
            if total_ml:
                ounces = round(total_ml / 29.5735 * 2) / 2
                amounts.append(f"{ounces:g} oz")
            if total_nursed:
                amounts.append(f"{round(total_nursed)}m nursed")
            amount_text = f" ({', '.join(amounts)})" if amounts else ""
            parts.append(
                f"{len(feeds)} feed{'s' if len(feeds) != 1 else ''}{amount_text} logged, "
                f"last at {_fmt_clock(last_feed)}."
            )
        return title, " ".join(parts), device_serial

    async def _persist_tokens(self) -> None:
        if self.account_id is None or self.token_snapshot is None:
            return
        tokens = self.token_snapshot()
        await self.store.update_account_tokens(
            self.account_id,
            api_token=tokens.get("api_token"),
            api_token_expiry=tokens.get("expiry"),
            refresh_token=tokens.get("refresh"),
            status="active",
        )


def _readiness_by_device(
    rows: list[OwletReading], max_gap_seconds: int
) -> dict[str, tuple[float, list[tuple[datetime, datetime]]]]:
    """{serial: (awake_seconds, naps)} using each sock's own intervals."""
    out: dict[str, tuple[float, list[tuple[datetime, datetime]]]] = {}
    serial: str | None = None
    awake_s = 0.0
    naps: list[tuple[datetime, datetime]] = []
    nap_start: datetime | None = None
    nap_end: datetime | None = None

    def close_nap() -> None:
        if nap_start and nap_end and (nap_end - nap_start).total_seconds() >= 900:
            naps.append((nap_start, nap_end))

    for reading, credited, _ in iter_device_intervals(rows, max_gap_seconds):
        if str(reading.device_serial) != serial:
            if serial is not None:
                close_nap()
                out[serial] = (awake_s, naps)
            serial = str(reading.device_serial)
            awake_s, naps, nap_start, nap_end = 0.0, [], None, None
        if is_offline_reading(reading) or credited <= 0:
            continue
        state = None if reading.sleep_state is None else str(reading.sleep_state)
        if state == "1":
            awake_s += credited
        elif state in ("8", "15"):
            if nap_end is not None and (reading.recorded_at - nap_end).total_seconds() > 600:
                close_nap()
                nap_start = None
            if nap_start is None:
                nap_start = reading.recorded_at
            nap_end = reading.recorded_at + timedelta(seconds=credited)
    if serial is not None:
        close_nap()
        out[serial] = (awake_s, naps)
    return out


def _naps_text(naps: list[tuple[datetime, datetime]], tz: Any) -> str:
    if not naps:
        return "No naps registered today."
    nap_total = sum((end - start).total_seconds() for start, end in naps)
    last_end = max(end for _, end in naps).astimezone(tz)
    return (
        f"{len(naps)} nap{'s' if len(naps) != 1 else ''} totalling "
        f"{_fmt_duration(nap_total)}, the last ending {_fmt_clock(last_end)}."
    )


def make_account_reauth(
    store: ReadingStore, client: OwletClient, account_id: int
) -> ReauthOnce:
    """Re-authenticate an account using its locally stored desktop password."""

    async def reauth() -> bool:
        account = await store.get_account(account_id)
        saved_pw = account.get("owlet_password")
        if not isinstance(saved_pw, str) or not saved_pw:
            return False
        await client.reauthenticate(saved_pw)
        try:
            await store.update_account_tokens(
                account_id,
                api_token=client.tokens.get("api_token"),
                api_token_expiry=client.tokens.get("expiry"),
                refresh_token=client.tokens.get("refresh"),
                status="active",
            )
        except Exception:
            logger.exception("Could not save refreshed Owlet tokens for account_id=%s", account_id)
        return True

    return reauth


@dataclass(frozen=True)
class AccountCollector:
    poller: Poller
    client: OwletClient

    @property
    def status(self) -> str:
        return self.poller.status

    @property
    def effective_interval(self) -> int | None:
        interval = self.poller.interval_seconds
        return interval if isinstance(interval, int) and interval > 0 else None

    async def close_client(self) -> None:
        try:
            await self.client.close()
        except Exception:
            logger.exception("Could not close the Owlet client for account_id=%s", self.poller.account_id)


class CollectorRegistry:
    """Owns runtime collectors. Account mutations are serialized by the app."""

    def __init__(self) -> None:
        self._entries: dict[int, AccountCollector] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, account_id: int) -> AccountCollector | None:
        return self._entries.get(account_id)

    def _scoped(self, ids: list[int] | None) -> Iterator[AccountCollector]:
        if ids is None:
            yield from self._entries.values()
        else:
            for account_id in ids:
                entry = self.get(account_id)
                if entry is not None:
                    yield entry

    def summary(self, ids: list[int]) -> tuple[bool, str]:
        statuses = {entry.status for entry in self._scoped(ids)}
        if not statuses:
            return False, "none"
        for worst in ("needs_signin", "retrying", "starting"):
            if worst in statuses:
                return True, worst
        return True, "ok"

    def alert_health(self, account_id: int) -> tuple[str, int]:
        entry = self.get(account_id)
        if entry is None:
            return "none", 0
        return entry.status, entry.poller.account_read_failures

    def recording_fault(self, ids: list[int]) -> bool:
        return any(entry.poller.recording_fault for entry in self._scoped(ids))

    def max_interval(self, ids: list[int] | None) -> int | None:
        return max(
            (interval for entry in self._scoped(ids) if (interval := entry.effective_interval) is not None),
            default=None,
        )

    def set_interval(self, account_id: int, interval: int) -> None:
        entry = self.get(account_id)
        if entry is not None:
            entry.poller.interval_seconds = interval

    def start(self, poller: Poller, client: OwletClient) -> None:
        account_id = poller.account_id
        if account_id is None or account_id in self._entries:
            raise ValueError(f"Cannot start a collector for account_id={account_id}")
        poller.start()
        self._entries[account_id] = AccountCollector(poller, client)

    async def replace(
        self, account_id: int, build_poller: Callable[[], Poller], client: OwletClient,
    ) -> None:
        await self.stop(account_id)
        # The linked poller registers its expected socks with the alert monitor
        # during construction. The old poller must forget them first.
        self.start(build_poller(), client)

    async def stop(self, account_id: int) -> None:
        entry = self.get(account_id)
        if entry is not None:
            await entry.poller.stop()
            del self._entries[account_id]
            await entry.close_client()

    async def stop_all(self) -> None:
        entries = list(self._entries.values())
        self._entries.clear()
        for entry in entries:
            await entry.poller.stop()
        for entry in entries:
            await entry.close_client()


async def create_account_poller(
    store: ReadingStore,
    account: dict[str, Any],
    interval_seconds: int,
    *,
    alert_monitor: AlertMonitor,
    password: str | None = None,
) -> tuple[Poller, OwletClient]:
    client = OwletClient(
        email=account.get("email") or None,
        password=password,
        region=str(account.get("region") or "world"),
        api_token=account.get("api_token"),
        api_token_expiry=account.get("api_token_expiry"),
        refresh_token=account.get("refresh_token"),
    )
    poller = build_account_poller(
        store, client, int(account["id"]), interval_seconds, alert_monitor=alert_monitor,
    )
    return poller, client


def build_account_poller(
    store: ReadingStore,
    client: OwletClient,
    account_id: int,
    interval_seconds: int,
    *,
    alert_monitor: AlertMonitor,
    connected: bool = False,
) -> Poller:
    """A poller for one account that can (re)discover its socks. Pass
    connected=True when the client has already connected (account linking)."""

    # No network here: the poller connects inside its own loop and retries.
    async def connect() -> None:
        await client.connect()
        client.discard_password()
        try:
            await store.update_account_tokens(
                account_id,
                api_token=client.tokens.get("api_token"),
                api_token_expiry=client.tokens.get("expiry"),
                refresh_token=client.tokens.get("refresh"),
                status="active",
            )
        except Exception:
            logger.exception("Could not save Owlet tokens for account_id=%s", account_id)

    poller = Poller(
        store=store,
        read_once=client.read_once,
        interval_seconds=interval_seconds,
        account_id=account_id,
        token_snapshot=lambda: client.tokens,
        connect=connect,
        reauth=make_account_reauth(store, client, account_id),
        alert_monitor=alert_monitor,
        discovered_serials=lambda: client.serials,
    )
    if connected:
        poller._connected = True
        poller._sync_discovered_serials()
    return poller


async def create_owlet_poller(
    store: ReadingStore,
    email: str,
    password: str,
    region: str,
    interval_seconds: int,
    account_id: int,
    *,
    alert_monitor: AlertMonitor,
) -> tuple[Poller, OwletClient]:
    account = {
        "id": account_id,
        "email": email,
        "region": region,
        "api_token": None,
        "api_token_expiry": None,
        "refresh_token": None,
    }
    return await create_account_poller(
        store, account, interval_seconds, alert_monitor=alert_monitor, password=password,
    )
