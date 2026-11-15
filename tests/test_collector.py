"""The collector keeps retrying, and sign-in problems are surfaced (review T1)."""

import asyncio
from types import SimpleNamespace

import pytest

from app.alerts import ALERTS
from app.auth_store import AuthStore
from app.main import create_app
from app.models import normalize_reading
from app.owlet_client import is_auth_error
from app.poller import Poller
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
