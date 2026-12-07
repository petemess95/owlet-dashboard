"""The collector keeps retrying, and sign-in problems are surfaced (review T1)."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.owlet_client as owlet_client_mod
from app.alerts import AlertMonitor, monotonic_now
from app.auth_store import AuthStore
from app.main import create_app
from app.models import OwletReading, normalize_reading
from app.owlet_client import OwletClient, PollResult, is_auth_error
from app.poller import Poller
from app.quality import FrozenVitalsDetector
from app.store import ReadingStore
from tests.conftest import client_for, make_user
from tests.conftest import test_settings as _settings


class OwletAuthenticationError(Exception):
    """Same class name as pyowletapi's sign-in failure (matched by name)."""


class OwletPasswordError(Exception):
    pass


class FakeStore:
    def __init__(self):
        self.readings = []
        self.statuses = []
        self.notifications = []
        self.token_writes = []

    async def insert_reading(self, reading, account_id=None):
        self.readings.append(reading)

    async def get_account(self, account_id):
        return {"dashboard_preferences": {}, "display_name": "x"}

    async def update_account_status(self, account_id, status):
        self.statuses.append((account_id, status))

    async def insert_custom_notification(self, **kwargs):
        self.notifications.append(kwargs)

    async def update_account_tokens(self, account_id, **kwargs):
        self.token_writes.append((account_id, kwargs))

    async def get_analysis_readings(self, **kwargs):
        return []

    async def get_care_events(self, **kwargs):
        return []


def _reading():
    return normalize_reading(
        {"heart_rate": 120, "oxygen_saturation": 97, "last_updated": "2026-11-14T01:00:00Z"},
        "SOCK1",
    )


def _run_poller(store, connect_errors, *, stop_after_connects=None, token_snapshot=None):
    """Run a poller whose connect raises each of connect_errors in turn, then
    succeeds. The loop stops inside read_once, or after stop_after_connects
    connect calls when connecting never succeeds."""
    calls = {"connect": 0}
    errors = list(connect_errors)

    async def connect():
        calls["connect"] += 1
        if stop_after_connects is not None and calls["connect"] >= stop_after_connects:
            poller._stop.set()
        if errors:
            raise errors.pop(0)

    async def read_once():
        poller._stop.set()
        return PollResult([_reading()])

    poller = Poller(
        store, read_once=read_once, interval_seconds=0, alert_monitor=AlertMonitor(), account_id=1,
        connect=connect, token_snapshot=token_snapshot,
    )
    poller._retry_delay = lambda: 0  # type: ignore[method-assign]
    asyncio.run(poller._run())
    return poller, calls["connect"]


def test_poller_retries_connect_until_it_succeeds():
    store = FakeStore()
    poller, connects = _run_poller(store, [OSError("no network"), OSError("no network")])
    assert connects == 3
    assert len(store.readings) == 1
    assert poller.status == "ok"
    assert store.statuses == []


def test_poller_marks_needs_reauth_once_on_signin_failure():
    store = FakeStore()
    poller, connects = _run_poller(
        store, [OwletAuthenticationError("Invalid login credentials") for _ in range(5)], stop_after_connects=5
    )
    assert connects == 5
    assert poller.status == "needs_signin"
    assert store.statuses == [(1, "needs_reauth")]
    assert [n["event_type"] for n in store.notifications] == ["owlet_signin_needed"]
    assert store.notifications[0]["severity"] == "critical"
    assert store.readings == []


def test_one_signin_failure_is_not_reported():
    store = FakeStore()
    poller, connects = _run_poller(store, [OwletAuthenticationError("rate limited")])
    assert connects == 2
    assert store.statuses == []
    assert store.notifications == []
    assert poller.status == "ok"


def test_signin_failure_clears_after_a_successful_read():
    store = FakeStore()
    poller, _ = _run_poller(
        store,
        [OwletAuthenticationError("Invalid login credentials") for _ in range(3)],
        token_snapshot=lambda: {"api_token": "t", "expiry": 1.0, "refresh": "r"},
    )
    assert store.statuses == [(1, "needs_reauth")]
    assert poller.needs_signin is False
    assert poller.status == "ok"
    assert store.token_writes
    assert store.token_writes[-1][1]["status"] == "active"


def test_failed_read_while_connected_keeps_the_normal_interval():
    """A blip on a connected collector must not slow alert recovery."""
    store = FakeStore()
    reads = 0
    delays = []

    async def read_once():
        nonlocal reads
        reads += 1
        if reads >= 4:
            poller._stop.set()
            return PollResult([_reading()])
        raise OSError("blip")

    poller = Poller(store, read_once=read_once, interval_seconds=0, alert_monitor=AlertMonitor(), account_id=1)

    def retry_delay():
        delays.append(1)
        return 0

    poller._retry_delay = retry_delay  # type: ignore[method-assign]
    asyncio.run(poller._run())
    assert delays == []
    assert len(store.readings) == 1
    assert poller.status == "ok"
    assert store.statuses == []


def test_is_auth_error_follows_the_cause_chain():
    try:
        try:
            raise OwletPasswordError("wrong password")
        except OwletPasswordError as inner:
            raise RuntimeError("connect failed") from inner
    except RuntimeError as exc:
        assert is_auth_error(exc) is True
    assert is_auth_error(OSError("no network")) is False


@pytest.mark.asyncio
async def test_boot_starts_a_poller_for_needs_reauth_account(tmp_path, monkeypatch):
    class FakeOwletClient:
        def __init__(self, *args, **kwargs):
            self.tokens = {}

        async def connect(self):
            await asyncio.sleep(3600)

        async def read_once(self):
            await asyncio.sleep(3600)

        def discard_password(self):
            pass

        async def close(self):
            pass

    monkeypatch.setattr("app.poller.OwletClient", FakeOwletClient)
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    auth = AuthStore(db_path)
    user, session = await make_user(auth, "alice@example.test")
    account = await store.create_account(
        email="sock@x.y", user_id=user["id"], refresh_token="r", status="needs_reauth"
    )
    app = create_app(store=store, settings=_settings(), start_poller=True, auth_store=auth)
    with client_for(app, session) as client:
        assert len(app.state.collectors) == 1
        poller = app.state.collectors.get(account["id"]).poller
        assert poller.account_id == account["id"]
        assert poller.alert_monitor is app.state.alert_monitor
        body = client.get("/api/alert-state").json()
        assert body["collecting"] is True
        assert body["collector_status"] == "starting"
    # Starting the poller must not flag the account by itself.
    assert (await store.get_account(account["id"]))["status"] == "needs_reauth"


@pytest.mark.asyncio
async def test_alert_state_collecting_is_per_user(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    auth = AuthStore(db_path)
    alice, alice_session = await make_user(auth, "alice@example.test")
    bob, bob_session = await make_user(auth, "bob@example.test")
    alice_acc = await store.create_account(email="alice-sock@x.y", user_id=alice["id"])
    await store.create_account(email="bob-sock@x.y", user_id=bob["id"])
    app = create_app(store=store, settings=_settings(), start_poller=False, auth_store=auth)

    app.state.collectors.start(
        SimpleNamespace(
            account_id=alice_acc["id"], interval_seconds=5, status="ok",
            start=lambda: None, stop=AsyncMock(), recording_fault=False,
        ),
        SimpleNamespace(close=AsyncMock()),
    )
    with client_for(app, alice_session) as client:
        body = client.get("/api/alert-state").json()
        assert body["collecting"] is True
        assert body["collector_status"] == "ok"
        tested = client.post("/api/alert/test", json={"level": "amber", "seconds": 1}).json()
        assert tested["collector_status"] == "ok"
    with client_for(app, bob_session) as client:
        body = client.get("/api/alert-state").json()
        assert body["collecting"] is False
        assert body["collector_status"] == "none"


def test_poller_mid_run_reauth_recovers_without_needs_signin():
    store = FakeStore()
    calls = {"read": 0, "reauth": 0}

    async def read_once():
        calls["read"] += 1
        if calls["read"] == 1:
            raise OwletAuthenticationError("token expired")
        poller._stop.set()
        return PollResult([_reading()])

    async def reauth():
        calls["reauth"] += 1
        return True

    poller = Poller(store, read_once=read_once, interval_seconds=0, alert_monitor=AlertMonitor(), account_id=1, reauth=reauth)
    asyncio.run(poller._run())
    assert calls["reauth"] == 1
    assert poller.needs_signin is False
    assert poller.status == "ok"
    assert store.statuses == []
    assert len(store.readings) == 1


def test_poller_falls_back_to_needs_signin_when_reauth_returns_false():
    store = FakeStore()
    reads = 0

    async def read_once():
        nonlocal reads
        reads += 1
        if reads >= 4:
            poller._stop.set()
        raise OwletAuthenticationError("Refresh token not valid")

    async def reauth():
        return False

    poller = Poller(store, read_once=read_once, interval_seconds=0, alert_monitor=AlertMonitor(), account_id=1, reauth=reauth)
    poller._retry_delay = lambda: 0  # type: ignore[method-assign]
    asyncio.run(poller._run())
    assert poller.needs_signin is True
    assert store.statuses == [(1, "needs_reauth")]


@pytest.mark.asyncio
async def test_owlet_client_times_out_hung_calls(monkeypatch):
    monkeypatch.setattr(owlet_client_mod, "REQUEST_TIMEOUT_SECONDS", 0.02)
    client = OwletClient(email="a@b.c", password="pw", region="world")

    async def hang(*args, **kwargs):
        await asyncio.sleep(5)

    client.api.authenticate = hang  # type: ignore[method-assign]
    with pytest.raises(asyncio.TimeoutError):
        await client.connect()

    client.socks = [SimpleNamespace(serial="S1", update_properties=hang)]  # type: ignore[assignment]
    with pytest.raises(asyncio.TimeoutError):
        await client.read_once()
    await client.close()


def test_frozen_vitals_detector_tracks_devices_independently():
    detector = FrozenVitalsDetector(frozen_after_seconds=90)
    t0 = datetime(2026, 11, 14, 1, 0, 0, tzinfo=UTC)
    for offset in (0, 50, 100):
        ts = t0 + timedelta(seconds=offset)
        r_a = OwletReading(
            device_serial="SOCK_A",
            recorded_at=ts,
            oxygen_saturation=97,
            heart_rate=120,
            raw={"base_station_on": 0},
        )
        r_b = OwletReading(
            device_serial="SOCK_B",
            recorded_at=ts,
            oxygen_saturation=98,
            heart_rate=125,
            raw={"base_station_on": 1},
        )
        marked_a = detector.mark(r_a)
        marked_b = detector.mark(r_b)
    assert marked_a.vitals_frozen is True
    assert marked_b.vitals_frozen is False


@pytest.mark.asyncio
async def test_reauth_transient_network_error_does_not_wedge_needs_signin():
    store = FakeStore()
    reauth_calls = 0

    async def read_once():
        if reauth_calls < 5:
            raise OwletAuthenticationError("token expired")
        poller._stop.set()
        return PollResult([OwletReading(
            device_serial="S1",
            recorded_at=datetime(2026, 11, 14, 1, 0, 0, tzinfo=UTC),
            oxygen_saturation=98,
            heart_rate=125,
        )])

    async def reauth():
        nonlocal reauth_calls
        reauth_calls += 1
        if reauth_calls <= 4:
            raise ConnectionError("temporary network blip")
        return True

    poller = Poller(store, read_once=read_once, interval_seconds=0, alert_monitor=AlertMonitor(), account_id=1, reauth=reauth)
    poller._retry_delay = lambda: 0  # type: ignore[method-assign]
    await poller._run()
    assert reauth_calls == 5
    assert poller.needs_signin is False
    assert poller.has_succeeded is True


@pytest.mark.asyncio
async def test_owlet_client_reauthenticate_preserves_tokens_on_failure():
    client = OwletClient(
        email="a@b.c",
        region="world",
        api_token="old-tok",
        api_token_expiry=9999999999.0,
        refresh_token="old-ref",
    )

    async def fail_connect():
        raise ConnectionError("offline")

    client.connect = fail_connect  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await client.reauthenticate("secret-pw")
    assert client.password is None
    assert client.api._auth_token == "old-tok"
    assert client.api._refresh == "old-ref"
    await client.close()


def test_normalize_reading_extracts_v2_and_v3_raw_timestamps_and_ms_epochs():
    # Smart Sock 2 payload: flattened properties omit last_updated, raw properties carry data_updated_at.
    v2 = normalize_reading(
        {
            "oxygen_saturation": 97,
            "heart_rate": 128,
            "OXYGEN_LEVEL": {"value": 97, "data_updated_at": "2026-12-03T10:00:05Z"},
            "HEART_RATE": {"value": 128, "data_updated_at": "2026-12-03T10:00:04Z"},
        },
        "SS2-1",
    )
    assert v2.timestamp_synthesized is False
    assert v2.recorded_at == datetime(2026, 12, 3, 10, 0, 5, tzinfo=UTC)

    # v3 raw payload with REAL_TIME_VITALS.data_updated_at and no top-level last_updated.
    v3 = normalize_reading(
        {
            "REAL_TIME_VITALS": {
                "value": '{"ox": 96, "hr": 124}',
                "data_updated_at": "2026-12-03T10:01:00Z",
            }
        },
        "SS3-1",
    )
    assert v3.timestamp_synthesized is False
    assert v3.recorded_at == datetime(2026, 12, 3, 10, 1, 0, tzinfo=UTC)

    # Millisecond epoch parses cleanly to UTC.
    ms = normalize_reading({"last_updated": 1_764_756_000_000, "oxygen_saturation": 98}, "SS3-2")
    assert ms.timestamp_synthesized is False
    assert ms.recorded_at == datetime.fromtimestamp(1_764_756_000, tz=UTC)


@pytest.mark.asyncio
async def test_poller_skips_duplicate_synthesized_inserts_and_future_readings(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="poller@example.test")
    now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
    poller = Poller(store, read_once=None, alert_monitor=AlertMonitor(), account_id=account["id"])
    poller._wall_clock = lambda: now.timestamp()

    # Two identical readings without source timestamps -> stored only once.
    r1 = normalize_reading({"oxygen_saturation": 97, "heart_rate": 130}, "AC1")
    r2 = normalize_reading({"oxygen_saturation": 97, "heart_rate": 130}, "AC1")
    assert r1.timestamp_synthesized is True
    await poller._process_reading(r1)
    await poller._process_reading(r2)

    # A far-future reading (> 120s ahead) is skipped from storage.
    future = normalize_reading(
        {
            "oxygen_saturation": 99,
            "heart_rate": 120,
            "last_updated": (now + timedelta(hours=3)).isoformat(),
        },
        "AC1",
    )
    await poller._process_reading(future)

    rows = await store.get_readings(hours=None, account_ids=[account["id"]])
    assert len(rows) == 1
    assert rows[0].oxygen_saturation == 97


@pytest.mark.asyncio
async def test_owlet_client_polls_all_socks_and_skips_cams(monkeypatch):
    class FakeAPI:
        def __init__(self, *_a, **_kw):
            self.tokens = {"api_token": "t", "expiry": 9999999999.0, "refresh": "r"}

        async def authenticate(self):
            return None

        async def get_devices(self):
            return [
                {"device": {"dsn": "CAM1", "oem_model": "owlet_cam2", "product_name": "Owlet Cam"}},
                {"device": {"dsn": "SOCK-A", "oem_model": "ss3", "product_name": "Dream Sock"}},
                {"device": {"dsn": "SOCK-B", "oem_model": "ss3", "product_name": "Dream Sock 2"}},
            ]

        async def close(self):
            return None

    class FakeSock:
        def __init__(self, _api, data):
            self.serial = data["dsn"]

        async def update_properties(self):
            return {
                "properties": {
                    "oxygen_saturation": 98 if self.serial == "SOCK-A" else 95,
                    "heart_rate": 130,
                    "last_updated": "2026-12-03T12:00:00Z",
                },
                "raw_properties": {},
            }

    monkeypatch.setattr(owlet_client_mod, "OwletAPI", FakeAPI)
    monkeypatch.setattr(owlet_client_mod, "Sock", FakeSock)

    client = OwletClient(email="twins@example.test", password="pw")
    await client.connect()
    assert [s.serial for s in client.socks] == ["SOCK-A", "SOCK-B"]
    result = await client.read_once()
    assert [r.device_serial for r in result.readings] == ["SOCK-A", "SOCK-B"]
    assert result.failures == {} and result.expected == ["SOCK-A", "SOCK-B"]
    await client.close()


def test_poller_rediscovers_devices_after_persistent_non_auth_failures():
    store = FakeStore()
    calls = {"connect": 0, "read": 0}

    async def connect():
        calls["connect"] += 1

    async def read_once():
        calls["read"] += 1
        if calls["read"] <= 5:
            raise OSError("stale sock endpoint")
        poller._stop.set()
        return PollResult([_reading()])

    poller = Poller(store, read_once=read_once, interval_seconds=0, alert_monitor=AlertMonitor(), account_id=1, connect=connect)
    poller._retry_delay = lambda: 0  # type: ignore[method-assign]
    asyncio.run(poller._run())
    assert calls["connect"] == 2
    assert calls["read"] == 6
    assert len(store.readings) == 1
    assert poller.status == "ok"


def test_poller_sets_recording_fault_on_db_write_failure_and_clears_on_recovery():
    monitor = AlertMonitor()

    class FlakyStore(FakeStore):
        def __init__(self):
            super().__init__()
            self.fail = True

        async def insert_reading(self, reading, account_id=None):
            if self.fail:
                raise OSError("disk full")
            await super().insert_reading(reading, account_id=account_id)

    store = FlakyStore()
    now = datetime.now(UTC)

    async def run_cycle():
        r1 = OwletReading(device_serial="SOCK1", recorded_at=now - timedelta(seconds=10), oxygen_saturation=80, heart_rate=130)
        r2 = OwletReading(device_serial="SOCK1", recorded_at=now - timedelta(seconds=5), oxygen_saturation=80, heart_rate=130)
        poller.read_once = lambda: asyncio.sleep(0, result=PollResult([r1]))
        await poller._poll_once()
        assert poller.recording_fault is True
        assert poller.status == "ok"

        store.fail = False
        poller.read_once = lambda: asyncio.sleep(0, result=PollResult([r2]))
        await poller._poll_once()
        assert poller.recording_fault is False
        assert len(store.readings) == 1
        assert monitor.state(1, [1], True, monotonic_now())["level"] == "red"

    poller = Poller(
        store, read_once=lambda: asyncio.sleep(0, result=PollResult([_reading()])),
        interval_seconds=5, account_id=1, alert_monitor=monitor,
    )
    asyncio.run(run_cycle())


@pytest.mark.asyncio
async def test_alert_state_exposes_recording_fault_per_user(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    auth = AuthStore(db_path)
    alice, alice_session = await make_user(auth, "alice-rec@example.test")
    bob, bob_session = await make_user(auth, "bob-rec@example.test")
    alice_acc = await store.create_account(email="alice-sock@x.y", user_id=alice["id"])
    await store.create_account(email="bob-sock@x.y", user_id=bob["id"])
    app = create_app(store=store, settings=_settings(), start_poller=False, auth_store=auth)

    app.state.collectors.start(
        SimpleNamespace(
            account_id=alice_acc["id"], interval_seconds=5, status="ok",
            start=lambda: None, stop=AsyncMock(), recording_fault=True,
        ),
        SimpleNamespace(close=AsyncMock()),
    )
    with client_for(app, alice_session) as client:
        assert client.get("/api/alert-state").json()["recording_fault"] is True
    with client_for(app, bob_session) as client:
        assert client.get("/api/alert-state").json()["recording_fault"] is False


# ---- Phase 0 item 5: credential vs transient sign-in errors ------------------

@pytest.mark.parametrize(
    ("message", "credential"),
    [
        ("Invalid login credentials", True),
        ("Refresh token not valid", True),
        ("No refresh token supplied", True),
        ("Username or password not supplied", True),
        ("Invalid id token", True),
        ("Invalid mini token", True),
        ("Supplied region not valid", True),
        ("Generic ayla mini error, contact dev", False),
        ("Generic ayla endpoint error, contact dev", False),
        ("Too many incorrect attempts", False),
        ("Ayla 404 error contact dev", False),
        ("API failure 403, contact dev", False),
        ("IdentityToolkit API failure 404, contact dev", False),
        ("Generic error contact dev, 503, upstream", False),
    ],
)
def test_is_credential_error(message, credential):
    from app.owlet_client import is_credential_error

    assert is_credential_error(OwletAuthenticationError(message)) is credential
    assert is_auth_error(OwletAuthenticationError(message)) is True


def test_is_credential_error_classes_and_wrapped_content_type_error():
    from app.owlet_client import is_credential_error

    assert is_credential_error(OwletPasswordError("x")) is True

    class ContentTypeError(Exception):
        pass

    wrapped = OwletAuthenticationError("Generic ayla mini error, contact dev")
    wrapped.__cause__ = ContentTypeError("text/html")
    assert is_credential_error(wrapped) is False


def test_three_transient_auth_blips_without_reauth_stay_active():
    store = FakeStore()
    poller, _ = _run_poller(
        store, [OwletAuthenticationError("Generic ayla mini error, contact dev") for _ in range(3)]
    )
    assert poller.needs_signin is False
    assert poller.status == "ok"
    assert store.statuses == []
    assert store.notifications == []


def test_real_credential_error_marks_needs_signin():
    store = FakeStore()
    poller, _ = _run_poller(
        store, [OwletPasswordError("wrong password") for _ in range(5)], stop_after_connects=5
    )
    assert poller.status == "needs_signin"
    assert store.statuses == [(1, "needs_reauth")]


@pytest.mark.asyncio
async def test_too_many_attempts_does_not_reauth_in_a_loop():
    from app.poller import RATE_LIMIT_BACKOFF_SECONDS, SIGNIN_RETRY_MAX_SECONDS

    store = FakeStore()
    clock = {"now": 1000.0}
    calls = {"reauth": 0}

    async def reauth():
        calls["reauth"] += 1
        raise OwletAuthenticationError("Too many incorrect attempts. Try again later")

    poller = Poller(store, read_once=None, interval_seconds=5, alert_monitor=AlertMonitor(), account_id=1, reauth=reauth)  # type: ignore[arg-type]
    poller._clock = lambda: clock["now"]
    expired = OwletAuthenticationError("Refresh token not valid")
    for _ in range(5):
        await poller._on_failure(expired)
        clock["now"] += 5
    assert calls["reauth"] == 1
    assert poller.needs_signin is False and store.statuses == []
    assert poller._retry_delay() == SIGNIN_RETRY_MAX_SECONDS
    clock["now"] += RATE_LIMIT_BACKOFF_SECONDS
    await poller._on_failure(expired)
    assert calls["reauth"] == 2


# ---- Phase 0 item 6: per-sock health -----------------------------------------

def _fresh(serial, seconds_ago=1.0, spo2=97):
    return OwletReading(
        device_serial=serial,
        recorded_at=datetime.now(UTC) - timedelta(seconds=seconds_ago),
        oxygen_saturation=spo2,
        heart_rate=125,
    )


@pytest.mark.asyncio
async def test_one_of_two_socks_failing_triggers_rediscovery_and_keeps_healthy_sock():
    from app.owlet_client import PollResult
    from app.poller import REDISCOVER_AFTER_FAILURES

    monitor = AlertMonitor()

    store = FakeStore()
    calls = {"connect": 0, "read": 0}

    async def connect():
        calls["connect"] += 1

    async def read_once():
        calls["read"] += 1
        return PollResult(
            readings=[_fresh("SOCK-A", seconds_ago=10 - calls["read"])],
            failures={"SOCK-B": OSError("sock endpoint gone")},
            expected=["SOCK-A", "SOCK-B"],
        )

    poller = Poller(
        store, read_once=read_once, interval_seconds=5, alert_monitor=monitor,
        account_id=1, connect=connect, discovered_serials=lambda: ["SOCK-A", "SOCK-B"],
    )
    for _ in range(8):
        await poller._poll_once()
    assert calls["connect"] == 1  # once, at the 5th failure in a row
    assert len(store.readings) == 8  # the healthy sock kept recording
    assert poller.consecutive_failures == 0 and poller.status == "ok"
    assert poller._sock_failures == {"SOCK-A": 0, "SOCK-B": 8}
    assert poller.expected_serials == {"SOCK-A", "SOCK-B"}
    devices = {d["device_serial"]: d for d in monitor.state(0, [1], True, monotonic_now())["devices"]}
    assert devices["SOCK-B"]["stale"] is True and devices["SOCK-B"]["read_failures"] == 8
    assert devices["SOCK-A"]["stale"] is False
    assert REDISCOVER_AFTER_FAILURES == 5


@pytest.mark.asyncio
async def test_rediscovery_drops_a_sock_no_longer_on_the_account():
    from app.owlet_client import PollResult

    monitor = AlertMonitor()

    store = FakeStore()
    client = SimpleNamespace(serials=["SOCK-A", "SOCK-B"])

    async def connect():
        client.serials = ["SOCK-A"]

    async def read_once():
        return PollResult([_fresh("SOCK-A")], {"SOCK-B": OSError("gone")}, list(client.serials))

    poller = Poller(
        store, read_once=read_once, interval_seconds=5, alert_monitor=monitor,
        account_id=1, connect=connect, discovered_serials=lambda: client.serials,
    )
    for _ in range(5):
        await poller._poll_once()
    assert poller.expected_serials == {"SOCK-A"}
    assert (1, "SOCK-B") not in monitor.trackers


@pytest.mark.asyncio
async def test_recording_fault_is_per_serial():
    from app.owlet_client import PollResult

    class PartlyBrokenStore(FakeStore):
        def __init__(self):
            super().__init__()
            self.broken = {"SOCK-A"}

        async def insert_reading(self, reading, account_id=None):
            if reading.device_serial in self.broken:
                raise OSError("disk full")
            await super().insert_reading(reading, account_id=account_id)

    store = PartlyBrokenStore()
    tick = {"n": 0}

    async def read_once():
        tick["n"] += 1
        age = 10 - tick["n"]
        return PollResult([_fresh("SOCK-A", age), _fresh("SOCK-B", age)], {}, ["SOCK-A", "SOCK-B"])

    poller = Poller(store, read_once=read_once, interval_seconds=5, alert_monitor=AlertMonitor(), account_id=1)
    await poller._poll_once()
    await poller._poll_once()
    # Sock B's successful insert must not clear sock A's fault.
    assert poller.recording_fault is True and poller.recording_error == "disk full"
    store.broken.clear()
    await poller._poll_once()
    assert poller.recording_fault is False and poller.recording_error is None


def test_build_account_poller_can_rediscover_when_already_connected():
    from app.poller import build_account_poller

    monitor = AlertMonitor()

    async def read_once():
        return None

    client = SimpleNamespace(read_once=read_once, tokens={}, serials=["SOCK-A"])
    poller = build_account_poller(FakeStore(), client, 1, 5, alert_monitor=monitor, connected=True)  # type: ignore[arg-type]
    assert poller.connect is not None and poller._connected is True
    assert poller.expected_serials == {"SOCK-A"}
    assert (1, "SOCK-A") in monitor.trackers
