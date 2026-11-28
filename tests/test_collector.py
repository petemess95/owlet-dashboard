"""The collector keeps retrying, and sign-in problems are surfaced (review T1)."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.alerts import ALERTS
from app.auth_store import AuthStore
from app.main import create_app
from app.models import OwletReading, normalize_reading
import app.owlet_client as owlet_client_mod
from app.owlet_client import OwletClient, is_auth_error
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


@pytest.fixture(autouse=True)
def _reset_alerts():
    ALERTS.reset()
    yield
    ALERTS.reset()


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
        return _reading()

    poller = Poller(
        store, read_once=read_once, interval_seconds=0, account_id=1,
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
        store, [OwletAuthenticationError("bad login") for _ in range(5)], stop_after_connects=5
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
        [OwletAuthenticationError("bad login") for _ in range(3)],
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
            return _reading()
        raise OSError("blip")

    poller = Poller(store, read_once=read_once, interval_seconds=0, account_id=1)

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
        pollers = app.state.owlet_state["pollers"]
        assert [p.account_id for p in pollers] == [account["id"]]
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

    async def stop(**kwargs):
        return None

    app.state.owlet_state.setdefault("pollers", []).append(
        SimpleNamespace(
            account_id=alice_acc["id"], interval_seconds=5, status="ok", client=None, stop=stop
        )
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
        return _reading()

    async def reauth():
        calls["reauth"] += 1
        return True

    poller = Poller(store, read_once=read_once, interval_seconds=0, account_id=1, reauth=reauth)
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
        raise OwletAuthenticationError("token expired")

    async def reauth():
        return False

    poller = Poller(store, read_once=read_once, interval_seconds=0, account_id=1, reauth=reauth)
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

    client.sock = SimpleNamespace(serial="S1", update_properties=hang)  # type: ignore[assignment]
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
        return OwletReading(
            device_serial="S1",
            recorded_at=datetime(2026, 11, 14, 1, 0, 0, tzinfo=UTC),
            oxygen_saturation=98,
            heart_rate=125,
        )

    async def reauth():
        nonlocal reauth_calls
        reauth_calls += 1
        if reauth_calls <= 4:
            raise ConnectionError("temporary network blip")
        return True

    poller = Poller(store, read_once=read_once, interval_seconds=0, account_id=1, reauth=reauth)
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
