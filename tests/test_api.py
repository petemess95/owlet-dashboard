import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from app.alerts import AlertMonitor
from app.auth_store import AuthStore
from app.config import Settings
from app.main import create_app
from app.models import OwletReading, normalize_reading
from app.store import ReadingStore
from tests.conftest import client_for, make_user, with_page_assets


def _test_settings(**kwargs):
    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


async def _default_account_id(store: ReadingStore):
    accounts = await store.list_accounts()
    if accounts:
        return accounts[0]["id"]
    return (await store.create_account(email="seed@example.test"))["id"]


@pytest.mark.parametrize(("action", "until_key"), [
    ("snooze", "snoozed_until"), ("acknowledge", "acknowledged_until"),
])
async def test_disconnect_warning_opt_in_and_scoped_action_race(app_bundle, monkeypatch, action, until_key):
    app, store, auth = app_bundle
    await store.init()
    owner, session = await make_user(auth, "owner-disconnect@example.test")
    other, other_session = await make_user(auth, "other-disconnect@example.test")
    account = await store.create_account(email="sock@example.test", user_id=owner["id"])
    await store.create_account(email="other-sock@example.test", user_id=other["id"])
    account_id = account["id"]
    now = 1_800_000_000.0
    monkeypatch.setattr("app.main.monotonic_now", lambda: now)

    def observe(spo2, sock_off=False):
        reading = OwletReading(
            device_serial="A1", recorded_at=datetime.fromtimestamp(now, UTC),
            oxygen_saturation=spo2, heart_rate=120, sock_off=sock_off,
        )
        app.state.alert_monitor.observe(account_id, "Baby", reading, 90, 86, now)

    observe(97)
    now += 1
    observe(97, sock_off=True)
    now += 90
    url = "/api/alert-state?supports=disconnected"
    path = f"/api/alert/{action}"
    with client_for(app, session) as client:
        legacy = client.get("/api/alert-state").json()
        assert legacy["level"] == "none" and not legacy["disconnected"]
        warning = client.get(url).json()
        assert warning["active_level"] == "amber" and warning["disconnected"]
        device = warning["devices"][0]
        assert device["reason"] == "disconnected"
        scope = {key: device[key] for key in ("account_id", "device_serial", "disconnect_id")}

        with client_for(app, other_session) as unrelated:
            assert unrelated.get(url).json()["devices"] == []
            assert unrelated.post(path, json=scope).json()[until_key] is None
        assert client.post(path).json()[until_key] is None
        for _ in range(2):
            now += 1
            observe(80)
        assert client.post(path, json=scope).json()[until_key] is None
        assert client.get(url).json()["active_level"] == "red"
        prefs = client.patch(
            f"/api/accounts/{account_id}",
            json={"dashboard_preferences": {"alert_disconnect_enabled": False, "alert_disconnect_seconds": 12}},
        ).json()["account"]["dashboard_preferences"]
        assert prefs["alert_disconnect_enabled"] is False and prefs["alert_disconnect_seconds"] == 30


async def _seed_reading(
    store: ReadingStore,
    timestamp: str,
    *,
    hr=120,
    spo2=96,
    battery=100,
    sleep_state=1,
    skin_temp=32,
    device_serial="AC123",
    account_id=None,
):
    await store.insert_reading(
        normalize_reading(
            {
                "heart_rate": hr,
                "oxygen_saturation": spo2,
                "sleep_state": sleep_state,
                "last_updated": timestamp,
                "battery": battery,
                "skin_temperature": skin_temp,
            },
            device_serial,
        ),
        account_id=account_id or await _default_account_id(store),
    )


@pytest.mark.asyncio
async def test_health_reports_app_version(tmp_path):
    from app.main import _app_version

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    _, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        health = client.get("/api/health").json()

    # The UI version badge reads this field; it must always be a usable string.
    assert health["version"] == _app_version()
    assert isinstance(health["version"], str) and health["version"]


@pytest.mark.asyncio
async def test_health_hides_database_path_when_signed_out(tmp_path):
    db_path = tmp_path / "private.sqlite3"
    store = ReadingStore(db_path)
    auth = AuthStore(db_path)
    _, session = await make_user(auth, "owner@example.test")
    app = create_app(
        store=store, settings=_test_settings(database_path=db_path),
        start_poller=False, auth_store=auth,
    )
    with client_for(app) as client:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json()["ok"] is True
        assert "database_path" not in response.json()
        client.cookies.set("owlet_session", "invalid-session")
        assert "database_path" not in client.get("/api/health").json()
        client.cookies.clear()
        client.cookies.set("owlet_session", session)
        assert client.get("/api/health").json()["database_path"] == str(db_path)


@pytest.mark.asyncio
async def test_account_api_is_public_metadata_only_and_scopes_data(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    first = await store.create_account(email="first@example.test")
    second = await store.create_account(
        email="second@example.test",
        region="world",
        display_name="Second baby",
        api_token="secret-api-token",
        api_token_expiry=12345,
        refresh_token="secret-refresh-token",
    )
    await _seed_reading(store, "2026-07-02T01:00:00Z", hr=120, spo2=98, device_serial="SAME", account_id=first["id"])
    await _seed_reading(store, "2026-07-02T01:00:00Z", hr=150, spo2=90, device_serial="SAME", account_id=second["id"])
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        accounts = client.get("/api/accounts").json()["accounts"]
        first_readings = client.get(f"/api/readings?account={first['id']}&hours=24").json()
        second_readings = client.get(f"/api/readings?account={second['id']}&hours=24").json()
        second_devices = client.get(f"/api/devices?account={second['id']}").json()["devices"]
        updated = client.patch(
            f"/api/accounts/{second['id']}",
            json={
                "display_name": "Second profile",
                "dashboard_preferences": {
                    "chart_visibility": {"heartRate": True},
                    "chart_settings": {
                        "window": "72", "smoothing": "15", "sleep_ballpark": True,
                        "challenge_bands": False, "sleep_highlight": True,
                    },
                    "secret": "ignored",
                },
            },
        ).json()["account"]

    assert len(accounts) == 2
    second_payload = next(account for account in accounts if account["id"] == second["id"])
    assert second_payload["display_name"] == "Second baby"
    assert second_payload["has_refresh_token"] is True
    assert updated["display_name"] == "Second profile"
    assert updated["dashboard_preferences"]["chart_visibility"] == {"heartRate": True}
    assert updated["dashboard_preferences"]["chart_settings"] == {
        "window": "72", "smoothing": "15", "sleep_ballpark": True,
    }
    assert "secret" not in updated["dashboard_preferences"]
    assert "refresh_token" not in second_payload
    assert "api_token" not in second_payload
    assert first_readings[0]["heart_rate"] == 120
    assert second_readings[0]["heart_rate"] == 150
    assert second_devices[0]["account_id"] == second["id"]


@pytest.mark.asyncio
async def test_summary_excludes_zero_offline_vitals_from_metric_averages(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    await _seed_reading(store, "2026-07-02T01:00:00Z", hr=120, spo2=98, skin_temp=31)
    await _seed_reading(store, "2026-07-02T01:05:00Z", hr=0, spo2=0, sleep_state=0, skin_temp=35)
    await _seed_reading(store, "2026-07-02T01:10:00Z", hr=140, spo2=96, skin_temp=33)
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        summary = client.get("/api/summary?hours=24").json()
        rollups = client.get("/api/rollups?bucket=hour&hours=24").json()

    assert summary["count"] == 3
    assert summary["valid_count"] == 2
    assert summary["offline_count"] == 1
    assert summary["heart_rate"]["avg"] == 130
    assert summary["oxygen_saturation"]["min"] == 96
    assert summary["skin_temperature"]["avg"] == 32
    assert summary["skin_temperature"]["min"] == 31
    assert rollups["rollups"][0]["offline_samples"] == 1
    assert rollups["rollups"][0]["avg_skin_temperature"] == 32


@pytest.mark.asyncio
async def test_sock_disconnected_nonzero_vitals_are_treated_as_offline(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    await _seed_reading(store, "2026-07-02T01:00:00Z", hr=120, spo2=98)
    await store.insert_reading(
        normalize_reading(
            {
                "heart_rate": 120,
                "oxygen_saturation": 98,
                "battery": 95,
                "last_updated": "2026-07-02T01:05:00Z",
                "sock_disconnected": True,
                "SOCK_DISCON_ALRT": {"value": 1},
                "alerts_mask": 16,
            },
            "AC123",
        ),
        account_id=await _default_account_id(store),
    )
    await _seed_reading(store, "2026-07-02T01:10:00Z", hr=130, spo2=97)
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        readings = client.get("/api/readings?hours=24").json()
        raw_readings = client.get("/api/readings?hours=24&include_raw=true").json()
        summary = client.get("/api/summary?hours=24").json()
        rollups = client.get("/api/rollups?bucket=hour&hours=24").json()

    assert readings[1]["sock_disconnected"] is True
    assert readings[1]["sock_off"] is False
    assert readings[1]["heart_rate"] == 0
    assert readings[1]["oxygen_saturation"] == 0
    assert readings[1]["movement"] == 0
    assert raw_readings[1]["heart_rate"] == 0
    assert raw_readings[1]["oxygen_saturation"] == 0
    # slimmed raw keeps the flags that explain WHY the row reads as offline
    assert raw_readings[1]["raw"]["sock_disconnected"] is True
    assert raw_readings[1]["raw"]["alerts_mask"] == 16
    assert summary["count"] == 3
    assert summary["valid_count"] == 2
    assert summary["offline_count"] == 1
    assert summary["heart_rate"]["avg"] == 125
    assert summary["oxygen_saturation"]["avg"] == 97.5
    assert summary["battery"]["avg"] == pytest.approx((100 + 95 + 100) / 3, abs=0.01)
    assert rollups["rollups"][0]["offline_samples"] == 1
    assert rollups["rollups"][0]["avg_battery"] == pytest.approx((100 + 95 + 100) / 3, abs=0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_number", ["NaN", "Infinity", "-Infinity", "true"])
async def test_account_preferences_ignore_nonfinite_numbers_and_booleans(app_bundle, invalid_number):
    app, store, auth = app_bundle
    user, session = await make_user(auth, "owner@example.test")
    account = await store.create_account(email="sock@example.test", user_id=user["id"])
    keys = ("o2_alert_threshold", "o2_warn_threshold", "o2_critical_threshold", "tz_offset_minutes")
    fields = ",".join(f'"{key}":{invalid_number}' for key in keys)
    body = '{"dashboard_preferences":{' + fields + '}}'

    with client_for(app, session) as client:
        response = client.patch(
            f"/api/accounts/{account['id']}",
            content=body,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 200
        assert not set(keys).intersection(response.json()["account"]["dashboard_preferences"])
        saved = client.get("/api/accounts").json()["accounts"][0]["dashboard_preferences"]
        assert not set(keys).intersection(saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_challenge", [True, False], ids=["legacy-closed", "no-challenges"])
async def test_historical_challenge_statistics(app_bundle, has_challenge):
    app, store, auth = app_bundle
    user, session = await make_user(auth, "owner@example.test")
    account_id = (await store.create_account(email="sock@example.test", user_id=user["id"]))["id"]
    await _seed_reading(store, "2026-07-02T00:00:00Z", spo2=97, account_id=account_id)
    await _seed_reading(store, "2026-07-02T01:00:00Z", spo2=89, battery=70, account_id=account_id)
    await _seed_reading(store, "2026-07-02T02:00:00Z", spo2=99, account_id=account_id)
    if has_challenge:
        async with aiosqlite.connect(store.db_path) as db:
            await db.execute(
                "INSERT INTO oxygen_challenges (account_id, start_time, end_time) VALUES (?, ?, ?)",
                (account_id, "2026-07-02T00:30:00+00:00", "2026-07-02T01:30:00+00:00"),
            )
            await db.commit()

    with client_for(app, session) as client:
        raw = client.get("/api/readings?hours=24&include_raw=true").json()
        projected = client.get("/api/readings?hours=24").json()
        summary = client.get("/api/summary?hours=24").json()
        insights = client.get("/api/insights?hours=24").json()
        rollups = client.get("/api/rollups?hours=24&bucket=hour").json()["rollups"]

    assert [r["oxygen_saturation"] for r in raw] == [97, 89, 99]
    assert [r["oxygen_saturation"] for r in projected] == [97, 89, 99]
    assert summary["challenge_count"] == int(has_challenge)
    assert summary["oxygen_saturation"]["avg"] == (98 if has_challenge else 95)
    assert summary["battery"]["avg"] == 90
    assert insights["breathing"]["low_oxygen_samples"] == int(not has_challenge)
    assert min(bucket["min_oxygen_saturation"] for bucket in rollups) == (97 if has_challenge else 89)
    assert min(bucket["avg_battery"] for bucket in rollups) == (100 if has_challenge else 70)


@pytest.mark.asyncio
async def test_notifications_endpoint_extracts_alerts_and_offline_periods(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    await store.insert_reading(
        normalize_reading(
            {
                "heart_rate": 0,
                "oxygen_saturation": 0,
                "battery": 82,
                "last_updated": "2026-07-02T01:00:00Z",
                "low_oxygen_alert": True,
                "SOCK_DISCON_ALRT": {"value": 1},
                "alerts_mask": 16,
            },
            "AC123",
        ),
        account_id=await _default_account_id(store),
    )
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        response = client.get("/api/notifications?hours=24")

    assert response.status_code == 200
    payload = response.json()
    event_types = {item["event_type"] for item in payload["items"]}
    assert "low_oxygen" in event_types
    assert "sock_disconnected" in event_types
    assert "offline_zero_vitals" not in event_types
    assert "alerts_mask" not in event_types
    assert "Owlet REAL_TIME_VITALS alert mask is 16" not in response.text
    assert payload["total"] == 2


@pytest.mark.asyncio
async def test_notifications_endpoint_does_not_derive_low_oxygen_from_readings(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    for timestamp, spo2 in [
        ("2026-07-02T01:00:00Z", 97),
        ("2026-07-02T01:01:00Z", 91),
        ("2026-07-02T01:02:00Z", 90),
        ("2026-07-02T01:03:00Z", 87),
    ]:
        await _seed_reading(store, timestamp, hr=130, spo2=spo2)
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        response = client.get("/api/notifications?hours=24")

    assert response.status_code == 200
    payload = response.json()
    assert payload["items"] == []
    assert payload["total"] == 0
    assert "Low oxygen reading" not in response.text
    assert "Critical oxygen reading" not in response.text
    assert "Measured SpO₂ dropped below" not in response.text


@pytest.mark.asyncio
async def test_widget_endpoint_returns_compact_status_payload(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    await _seed_reading(store, "2026-07-02T01:00:00Z", hr=120, spo2=98)
    await _seed_reading(store, "2026-07-02T01:05:00Z", hr=130, spo2=96)
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        payload = client.get("/api/widget?hours=24").json()

    assert payload["oxygen_now"] == 96
    assert payload["oxygen_avg"] == 97
    assert payload["heart_rate"] == 130
    assert payload["sock_reporting"] is True
    assert payload["trend"] in {"improving", "worsening", "stable"}

    await _seed_reading(store, "2026-07-02T01:10:00Z", hr=0, spo2=0)
    with client_for(app, session) as client:
        offline_payload = client.get("/api/widget?hours=24").json()
    assert offline_payload["sock_reporting"] is False


@pytest.mark.asyncio
async def test_widget_payload_matches_seeded_response_with_one_analysis_load(app_bundle, monkeypatch):
    app, store, auth = app_bundle
    user, session = await make_user(auth, "owner@example.test")
    account_id = (await store.create_account(email="sock@example.test", user_id=user["id"]))["id"]

    for timestamp, oxygen, extra in [
        ("2025-07-02T00:00:00Z", 89, {"low_oxygen_alert": True}),
        ("2025-07-02T02:00:00Z", 95, {}),
        ("2025-07-02T02:05:00Z", 99, {}),
        ("2025-07-02T02:10:00Z", 88, {"sock_off": True}),
        ("2025-07-02T02:15:00Z", 85, {"battery_minutes": 51, "signal_strength": -48}),
    ]:
        reading = normalize_reading(
            {"last_updated": timestamp, "oxygen_saturation": oxygen, "heart_rate": 120, "battery": 82, **extra},
            "AC123",
        )
        await store.insert_reading(reading, account_id=account_id)

    async with aiosqlite.connect(store.db_path) as db:
        await db.execute(
            "INSERT INTO oxygen_challenges (account_id, start_time, end_time) VALUES (?, ?, ?)",
            (account_id, "2025-07-02T02:14:00+00:00", "2025-07-02T02:16:00+00:00"),
        )
        await db.commit()

    load_readings = AsyncMock(wraps=store.get_analysis_readings)
    monkeypatch.setattr(store, "get_analysis_readings", load_readings)
    with client_for(app, session) as client:
        response = client.get(f"/api/widget?hours=1&device=AC123&account={account_id}")

    assert response.status_code == 200
    # Captured from /api/widget with these rows before sharing the analysis load.
    assert response.json() == {
        "updated_at": "2025-07-02T02:15:00Z",
        "sock_reporting": True,
        "window": "1h",
        "oxygen_now": 85.0,
        "oxygen_avg": 97.0,
        "heart_rate": 120.0,
        "trend": "improving",
        "trend_sentence": "Average oxygen is trending up by 4.0 points in the recent half of this window.",
        "battery": 82.0,
        "battery_minutes": 51.0,
        "charging": False,
        "signal_strength": -48.0,
        "notification_count": 2,
        "unread_notifications": 2,
        "latest_notification": {
            "device_serial": "AC123",
            "recorded_at": "2025-07-02T02:10:00+00:00",
            "event_type": "sock_off",
            "severity": "warning",
            "title": "Sock off",
            "message": "Owlet reports that the sock is off.",
            "heart_rate": 120.0,
            "oxygen_saturation": 88.0,
            "battery": 82.0,
            "sleep_state": None,
            "details": {"source": "sock_off"},
            "id": 2,
            "read_at": None,
        },
    }
    load_readings.assert_awaited_once_with(
        hours=1, limit=100_000, device_serial="AC123", account_id=None, account_ids=[account_id]
    )


@pytest.mark.asyncio
async def test_api_returns_readings_and_summary(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    await store.insert_reading(
        normalize_reading(
            {"heart_rate": 120, "oxygen_saturation": 98, "last_updated": "2026-07-02T01:00:00Z"},
            "AC123",
        ),
        account_id=await _default_account_id(store),
    )
    await store.insert_reading(
        normalize_reading(
            {"heart_rate": 130, "oxygen_saturation": 96, "last_updated": "2026-07-02T02:00:00Z"},
            "AC123",
        ),
        account_id=await _default_account_id(store),
    )

    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        readings = client.get("/api/readings?hours=24").json()
        summary = client.get("/api/summary?hours=24").json()

    assert len(readings) == 2
    assert readings[0]["device_serial"] == "AC123"
    assert readings[1]["heart_rate"] == 130
    assert "raw" not in readings[0]
    assert summary["count"] == 2
    assert summary["heart_rate"]["trend"] == "up"

    with client_for(app, session) as client:
        raw_readings = client.get("/api/readings?hours=24&include_raw=true").json()

    # Stored raw is slimmed to the dynamic whitelist — the static Ayla envelope
    # (and pyowletapi's duplicate flattened vitals) no longer bloat every row.
    assert "heart_rate" not in raw_readings[0]["raw"]
    assert raw_readings[0]["heart_rate"] == 120   # ...because the value lives in its column


@pytest.mark.asyncio
async def test_api_lists_and_filters_devices(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    await _seed_reading(store, "2026-07-02T01:00:00Z", hr=120, spo2=98, device_serial="AC123")
    await _seed_reading(store, "2026-07-02T02:00:00Z", hr=130, spo2=96, device_serial="AC999")

    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(
        store=store,
        settings=_test_settings(),
        start_poller=False,
        auth_store=auth,
    )

    with client_for(app, session) as client:
        devices = client.get("/api/devices").json()["devices"]
        readings = client.get("/api/readings?device=AC999").json()
        summary = client.get("/api/summary?device=AC999").json()

    assert {device["serial"] for device in devices} == {"AC123", "AC999"}
    assert readings[0]["device_serial"] == "AC999"
    assert summary["device_serial"] == "AC999"
    assert summary["count"] == 1


@pytest.mark.asyncio
async def test_api_defaults_to_all_data_and_still_supports_hours_filter(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()

    for timestamp, hr in [
        ("2026-06-30T02:00:00Z", 110),
        ("2026-07-02T01:00:00Z", 120),
        ("2026-07-02T02:00:00Z", 130),
    ]:
        await store.insert_reading(
            normalize_reading(
                {"heart_rate": hr, "oxygen_saturation": 97, "last_updated": timestamp},
                "AC123",
            ),
            account_id=await _default_account_id(store),
        )

    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        all_readings = client.get("/api/readings").json()
        recent_readings = client.get("/api/readings?hours=24").json()
        all_summary = client.get("/api/summary").json()

    assert [row["heart_rate"] for row in all_readings] == [110, 120, 130]
    assert [row["heart_rate"] for row in recent_readings] == [120, 130]
    assert all_summary["window"] == "all"
    assert all_summary["count"] == 3


@pytest.mark.asyncio
async def test_api_exposes_insights_and_rollups(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    await _seed_reading(store, "2026-07-03T10:00:00Z", hr=100, spo2=92, sleep_state=8)
    await _seed_reading(store, "2026-07-03T10:05:00Z", hr=110, spo2=93, sleep_state=15)
    await _seed_reading(store, "2026-07-03T10:10:00Z", hr=120, spo2=96, sleep_state=1)
    await _seed_reading(store, "2026-07-03T11:00:00Z", hr=120, spo2=96, sleep_state=1)
    await _seed_reading(store, "2026-07-03T11:05:00Z", hr=130, spo2=97, sleep_state=1)
    # The 5-minute spacing reads as continuous only at the 5-minute poll; the
    # routes must take the duration cap from the account's own interval.
    await store.update_account_preferences(
        await _default_account_id(store), poll_interval_seconds=300
    )

    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        insights = client.get("/api/insights").json()
        rollups = client.get("/api/rollups?bucket=hour").json()

    assert insights["breathing"]["direction"] == "improving"
    assert insights["sleep"]["sleep_seconds"] == 600
    assert rollups["bucket"] == "hour"
    assert [row["avg_oxygen_saturation"] for row in rollups["rollups"]] == [93.67, 96.5]


@pytest.mark.asyncio
async def test_insights_at_default_poll_cap_long_gaps(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    await _seed_reading(store, "2026-07-03T10:00:00Z", hr=100, spo2=92, sleep_state=8)
    await _seed_reading(store, "2026-07-03T10:05:00Z", hr=110, spo2=93, sleep_state=8)
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        insights = client.get("/api/insights").json()
        rollups = client.get("/api/rollups?bucket=hour").json()["rollups"]

    # Default 5 s cadence: a 5-minute gap credits 90 s, the rest is offline.
    assert insights["sleep"]["sleep_seconds"] == 90
    assert rollups[0]["sleep_seconds"] == 90
    assert rollups[0]["unmeasured_seconds"] == 210


@pytest.mark.asyncio
async def test_home_endpoint_serves_html(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    await store.create_account(email="sock@example.test")  # adopted by the first user below
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        home = client.get("/")
        home_page = with_page_assets(client, home.text)

    assert home.status_code == 200
    assert "/insights.js" in home_page


def test_legacy_data_page_redirects_to_today(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    app = create_app(store=store, settings=_test_settings(), start_poller=False)

    with client_for(app) as client:
        response = client.get("/data", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/"

        query = "focus=2026-07-02T01%3A00%3A00%2B00%3A00&span=45&label=Dip%20to%2089%25"
        response = client.get(f"/data?{query}", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == f"/?{query}"


@pytest.mark.parametrize("suffix", ["", "/api/health", "/api/readings"])
def test_retired_share_urls_return_404(tmp_path, suffix):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    app = create_app(store=store, settings=_test_settings(), start_poller=False)

    with client_for(app) as client:
        response = client.get(f"/share/former-token-with-enough-length{suffix}", follow_redirects=False)
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_pwa_assets_are_served(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        manifest = client.get("/manifest.webmanifest")
        worker = client.get("/sw.js")
        favicon = client.get("/favicon.ico")
        logo = client.get("/logo.svg")
        icon_32 = client.get("/icon-32.png")
        icon_180 = client.get("/icon-180.png")
        icon_192 = client.get("/icon-192.png")
        icon_512 = client.get("/icon-512.png")

    assert manifest.status_code == 200
    payload = manifest.json()
    assert payload["id"] == "/"
    assert payload["display"] == "standalone"
    assert payload["start_url"] == "/"
    assert {icon["sizes"] for icon in payload["icons"]} >= {"32x32", "192x192", "512x512"}
    assert worker.status_code == 200
    assert "CACHE_NAME" in worker.text
    assert "owlet-dashboard-v6" in worker.text
    assert "networkFirst" in worker.text     # styles/scripts/navigations must not be served cache-first
    assert "/favicon.ico" in worker.text
    assert "/logo.svg" in worker.text
    assert favicon.status_code == 200
    assert favicon.headers["content-type"] == "image/x-icon"
    assert logo.status_code == 200
    assert logo.headers["content-type"] == "image/svg+xml"
    assert "Owlet Dashboard logo" in logo.text
    for icon in (icon_32, icon_180, icon_192, icon_512):
        assert icon.status_code == 200
        assert icon.headers["content-type"] == "image/png"
        assert icon.content.startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_bundled_fonts_are_served_and_precached(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    font_files = [
        "source-sans-3-latin-400-normal.woff2",
        "source-sans-3-latin-600-normal.woff2",
        "source-sans-3-latin-700-normal.woff2",
        "source-serif-4-latin-400-normal.woff2",
        "source-serif-4-latin-600-normal.woff2",
    ]

    with client_for(app, session) as client:
        font = client.get(f"/fonts/{font_files[0]}")
        missing = client.get("/fonts/nope.woff2")
        licence = client.get("/fonts/LICENSE-SourceSans3.txt")
        traversal = client.get("/fonts/..%2Ftheme.css")
        worker = client.get("/sw.js")

    assert font.status_code == 200
    assert font.headers["content-type"] == "font/woff2"
    assert font.content.startswith(b"wOF2")
    assert missing.status_code == 404
    assert licence.status_code == 404
    assert traversal.status_code == 404
    assert "owlet-dashboard-v6" in worker.text
    for name in font_files:
        assert f"/fonts/{name}" in worker.text


@pytest.mark.asyncio
async def test_page_assets_are_public_no_cache_and_strictly_named(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    app = create_app(store=store, settings=_test_settings(), start_poller=False)

    # The assets can be loaded without a session.
    with client_for(app) as anon:
        css = anon.get("/static/pages/night.css")
        js = anon.get("/static/pages/night.js")
        rejected = [
            anon.get(path).status_code
            for path in (
                "/static/pages/missing.js",
                "/static/pages/night.CSS",
                "/static/pages/night.css.map",
                "/static/pages/..%2Ftheme.css",
                "/static/pages/%2E%2E%2F..%2Fmain.py",
                "/static/pages/..%5C..%5Cmain.py",
                "/static/pages/night",
            )
        ]
        worker = anon.get("/sw.js").text

    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    assert js.status_code == 200 and js.headers["content-type"].startswith("application/javascript")
    assert css.headers["cache-control"] == js.headers["cache-control"] == "no-cache"
    assert rejected == [404] * len(rejected)
    # They change every release: never cache-first in the service worker.
    immutable = worker.split("const IMMUTABLE = [", 1)[1].split("];", 1)[0]
    assert "/static/pages/" not in immutable


@pytest.mark.asyncio
async def test_poll_interval_preference_updates_account_and_live_poller(tmp_path):
    from types import SimpleNamespace

    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    auth = AuthStore(db_path)
    user, session = await make_user(auth, "owner@example.test")
    account = await store.create_account(email="sock@x.y", user_id=user["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    async def stop():
        pass

    fake_poller = SimpleNamespace(
        account_id=account["id"], interval_seconds=30, start=lambda: None, stop=stop
    )
    app.state.collectors.start(fake_poller, SimpleNamespace(close=AsyncMock()))

    with client_for(app, session) as client:
        updated = client.patch(
            f"/api/accounts/{account['id']}", json={"poll_interval_seconds": 10}
        ).json()["account"]
        assert updated["poll_interval_seconds"] == 10
        assert fake_poller.interval_seconds == 10
        # values outside the whitelist are ignored
        rejected = client.patch(
            f"/api/accounts/{account['id']}", json={"poll_interval_seconds": 7}
        ).json()["account"]
        assert rejected["poll_interval_seconds"] == 10
        assert fake_poller.interval_seconds == 10


@pytest.mark.asyncio
async def test_night_and_rhythms_pages_are_session_gated(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app) as anon:
        for path in ("/night", "/rhythms"):
            response = anon.get(path, follow_redirects=False)
            assert response.status_code == 303 and response.headers["location"] == "/login"

    with client_for(app, session) as client:
        night = client.get("/night")
        assert night.status_code == 200
        assert '<link rel="stylesheet" href="/static/pages/night.css" />' in night.text
        assert '<script src="/static/pages/night.js"></script>' in night.text
        night_js = client.get("/static/pages/night.js").text
        assert "The night, minute by minute" in night_js
        assert "/api/rollups?bucket=5m&hours=336" in night_js
        rhythms = client.get("/rhythms")
        assert rhythms.status_code == 200
        assert '<link rel="stylesheet" href="/static/pages/rhythms.css" />' in rhythms.text
        assert '<script src="/static/pages/rhythms.js"></script>' in rhythms.text
        with_page_assets(client, rhythms.text)


@pytest.mark.asyncio
async def test_care_events_crud_and_tenancy(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    auth = AuthStore(db_path)
    owner, owner_session = await make_user(auth, "owner@example.test")
    other, other_session = await make_user(auth, "other@example.test")
    await store.create_account(email="sock@x.y", user_id=owner["id"])
    await store.create_account(email="other@x.y", user_id=other["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, owner_session) as client:
        created = client.post("/api/events", json={"kind": "O2 on", "note": "starting flow"}).json()["event"]
        with_time = client.post(
            "/api/events", json={"kind": "Sock off", "at": "2026-07-12T18:30:00+00:00"}
        ).json()["event"]
        listed = client.get("/api/events?hours=8760").json()["events"]
        bad = client.post("/api/events", json={"kind": ""})
        bad_time = client.post("/api/events", json={"kind": "Feed", "at": "not-a-time"})

    assert created["kind"] == "O2 on"
    assert created["note"] == "starting flow"
    assert with_time["at"].startswith("2026-07-12T18:30:00")
    assert {event["id"] for event in listed} >= {created["id"], with_time["id"]}
    assert bad.status_code == 400
    assert bad_time.status_code == 400

    with client_for(app, other_session) as other_client:
        assert other_client.get("/api/events?hours=8760").json()["events"] == []
        assert other_client.delete(f"/api/events/{created['id']}").status_code == 404

    with client_for(app, owner_session) as client:
        assert client.delete(f"/api/events/{created['id']}").json() == {"ok": True}
        remaining = client.get("/api/events?hours=8760").json()["events"]
    assert [event["id"] for event in remaining] == [with_time["id"]]


@pytest.mark.asyncio
async def test_unlink_account_removes_it_and_its_data_scoped(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    owner, owner_session = await make_user(auth, "owner@example.test")
    other, other_session = await make_user(auth, "other@example.test")
    mine = await store.create_account(email="sock@x.y", user_id=owner["id"])
    theirs = await store.create_account(email="theirs@x.y", user_id=other["id"])
    await _seed_reading(store, "2026-07-02T01:00:00Z", account_id=mine["id"])
    await _seed_reading(store, "2026-07-02T01:05:00Z", account_id=mine["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, owner_session) as client:
        # can't delete another tenant's account
        assert client.delete(f"/api/accounts/{theirs['id']}").status_code == 404
        # own account: gone, along with its readings
        assert client.delete(f"/api/accounts/{mine['id']}").json() == {"ok": True}
        assert client.get("/api/accounts").json()["accounts"] == []
        # second delete is a 404
        assert client.delete(f"/api/accounts/{mine['id']}").status_code == 404

    assert await store.get_readings(hours=None, account_ids=[mine["id"]]) == []
    assert (await store.list_accounts(user_id=other["id"]))[0]["id"] == theirs["id"]


@pytest.mark.asyncio
async def test_relinking_same_owlet_email_updates_not_duplicates(tmp_path, monkeypatch):
    import app.main as main_module

    class FakeOwletClient:
        counter = 0

        def __init__(self, email=None, password=None, region="world", **kwargs):
            FakeOwletClient.counter += 1
            self._n = FakeOwletClient.counter

        async def connect(self):
            return None

        def discard_password(self):
            return None

        @property
        def tokens(self):
            return {"api_token": f"tok{self._n}", "expiry": None, "refresh": f"ref{self._n}"}

        async def close(self):
            return None

    monkeypatch.setattr(main_module, "OwletClient", FakeOwletClient)

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        first = client.post("/api/accounts", json={"email": "SOCK@owlet.test", "password": "pw"})
        assert first.status_code == 200
        second = client.post("/api/accounts", json={"email": "sock@owlet.test", "password": "pw"})
        assert second.status_code == 200
        accounts = client.get("/api/accounts").json()["accounts"]

    # same Owlet login (case-insensitive) collapses to one account, tokens refreshed
    assert len(accounts) == 1
    assert first.json()["account"]["id"] == second.json()["account"]["id"]
    refreshed = await store.get_account(accounts[0]["id"])
    assert refreshed["refresh_token"] == "ref2"


@pytest.mark.asyncio
async def test_disconnect_keeps_data_and_reactivates_on_relink(tmp_path, monkeypatch):
    import app.main as main_module

    class FakeOwletClient:
        def __init__(self, email=None, password=None, region="world", **kwargs):
            pass

        async def connect(self):
            return None

        def discard_password(self):
            return None

        @property
        def tokens(self):
            return {"api_token": "tok", "expiry": None, "refresh": "ref"}

        async def close(self):
            return None

    monkeypatch.setattr(main_module, "OwletClient", FakeOwletClient)

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    account = await store.create_account(
        email="sock@owlet.test", user_id=user["id"], owlet_password="pw"
    )
    await _seed_reading(store, "2026-07-02T01:00:00Z", account_id=account["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        # log out: non-destructive — drops off the picker and home falls to onboarding
        assert client.post(f"/api/accounts/{account['id']}/disconnect").json() == {"ok": True}
        assert client.get("/api/accounts").json()["accounts"] == []
        assert "link your owlet sock" in client.get("/").text.lower()
        # disconnecting a stranger's / missing account is a 404
        assert client.post("/api/accounts/9999/disconnect").status_code == 404

    # the row and its readings survive; stored credentials are wiped
    row = await store.get_account(account["id"])
    assert row["status"] == "disconnected"
    assert row["refresh_token"] is None and row["owlet_password"] is None
    assert len(await store.get_readings(hours=None, account_ids=[account["id"]])) == 1

    # re-linking the same login reactivates THIS account (same id) with data intact
    with client_for(app, session) as client:
        relink = client.post("/api/accounts", json={"email": "sock@owlet.test", "password": "pw"})
        assert relink.status_code == 200
        assert relink.json()["account"]["id"] == account["id"]
    reactivated = await store.get_account(account["id"])
    assert reactivated["status"] == "active"
    assert len(await store.get_readings(hours=None, account_ids=[account["id"]])) == 1


@pytest.fixture
def fake_owlet_clients(monkeypatch):
    import app.main as main_module
    import app.poller as poller_module

    instances = []

    class FakeOwletClient:
        def __init__(self, email=None, password=None, region="world", **kwargs):
            self.closed = False
            self.close_calls = 0
            self.serials = ["SOCK-A"]
            instances.append(self)

        async def connect(self):
            return None

        def discard_password(self):
            return None

        @property
        def tokens(self):
            return {"api_token": "tok", "expiry": None, "refresh": "ref"}

        async def read_all(self):
            await asyncio.sleep(3600)

        async def read_once(self):
            await asyncio.sleep(3600)

        async def close(self):
            self.closed = True
            self.close_calls += 1

    monkeypatch.setattr(main_module, "OwletClient", FakeOwletClient)
    monkeypatch.setattr(poller_module, "OwletClient", FakeOwletClient)
    return instances


@pytest.mark.asyncio
async def test_relink_keeps_saved_poll_interval(tmp_path, fake_owlet_clients):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    _, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=True, auth_store=auth)
    login = {"email": "sock@owlet.test", "password": "pw"}

    with client_for(app, session) as client:
        first = client.post("/api/accounts", json=login)
        assert first.status_code == 200
        account_id = first.json()["account"]["id"]
        registry = app.state.collectors
        first_poller = registry.get(account_id).poller
        updated = client.patch(f"/api/accounts/{account_id}", json={"poll_interval_seconds": 10})
        assert updated.status_code == 200
        relinked = client.post("/api/accounts", json=login)
        assert relinked.status_code == 200
        assert relinked.json()["account"]["id"] == account_id
        assert len(registry) == 1
        replacement = registry.get(account_id)
        assert replacement.poller is not first_poller
        assert replacement.effective_interval == 10
        assert not first_poller.is_running
        assert fake_owlet_clients[0].closed is True
        assert replacement.client is fake_owlet_clients[1]

    assert not replacement.poller.is_running
    assert not registry
    assert all(c.closed and c.close_calls == 1 for c in fake_owlet_clients)


@pytest.mark.asyncio
async def test_linked_account_poller_can_rediscover(tmp_path, fake_owlet_clients):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    _, session = await make_user(auth, "rediscover@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=True, auth_store=auth)
    with client_for(app, session) as client:
        linked = client.post("/api/accounts", json={"email": "sock@owlet.test", "password": "pw"})
        assert linked.status_code == 200
        poller = app.state.collectors.get(linked.json()["account"]["id"]).poller
        assert poller.connect is not None
        assert poller._connected is True  # already connected while linking


@pytest.mark.parametrize("legacy_choice", [
    {"backend": "https://dashboard.example"},
    {"mode": "remote"},
    {"mode": "remote", "backend": "javascript:alert(1)"},
])
@pytest.mark.asyncio
async def test_desktop_upgrade_clears_remote_choice_and_starts_collecting(
    tmp_path, fake_owlet_clients, legacy_choice,
):
    db_path = tmp_path / "owlet.sqlite3"
    config = tmp_path / "desktop-config.json"
    unrelated = {"future_setting": {"example": True}}
    config.write_text(json.dumps({**legacy_choice, **unrelated}), encoding="utf-8")
    store = ReadingStore(db_path)
    await store.init()
    auth = AuthStore(db_path)
    user, _ = await make_user(auth, "admin")
    account = await store.create_account(
        email="sock@owlet.test", user_id=user["id"], owlet_password="pw",
    )
    app = create_app(
        store=store, settings=_test_settings(desktop_mode=True, database_path=db_path),
        auth_store=auth,
    )

    with client_for(app) as client:
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200
        assert "/static/pages/now.js" in home.text
        if "backend" in legacy_choice:
            assert legacy_choice["backend"] not in home.text
        assert "location.replace" not in home.text
        assert json.loads(config.read_text(encoding="utf-8")) == unrelated
        assert client.get("/api/alert-state").json()["collecting"] is True
        assert len(app.state.collectors) == 1
        poller = app.state.collectors.get(account["id"]).poller
        assert poller.account_id == account["id"]
        assert poller.is_running


def test_desktop_logout_keeps_the_other_collector_and_its_alerts(tmp_path, fake_owlet_clients):
    db_path = tmp_path / "owlet.sqlite3"
    app = create_app(settings=_test_settings(desktop_mode=True, database_path=db_path))

    with client_for(app) as client:
        first = client.post("/api/accounts", json={"email": "first@owlet.test", "password": "pw"})
        second = client.post("/api/accounts", json={"email": "second@owlet.test", "password": "pw"})
        assert first.status_code == second.status_code == 200
        first_id = first.json()["account"]["id"]
        second_id = second.json()["account"]["id"]
        registry = app.state.collectors
        first_poller = registry.get(first_id).poller
        second_poller = registry.get(second_id).poller

        assert client.post(f"/api/accounts/{first_id}/disconnect").json() == {"ok": True}
        assert not first_poller.is_running
        assert len(registry) == 1
        assert registry.get(first_id) is None
        assert registry.get(second_id).poller is second_poller
        assert second_poller.is_running
        assert fake_owlet_clients[0].closed is True
        assert fake_owlet_clients[1].closed is False
        assert [a["id"] for a in client.get("/api/accounts").json()["accounts"]] == [second_id]
        assert "/static/pages/now.js" in client.get("/").text

        # The surviving poller processes new samples through production storage and alert code.
        now = datetime.now(UTC)
        for recorded_at in (now - timedelta(seconds=1), now):
            client.portal.call(second_poller._process_reading, OwletReading(
                device_serial="SOCK-B", recorded_at=recorded_at, oxygen_saturation=80, heart_rate=120,
            ))
        assert len(client.get("/api/readings", params={"account": second_id}).json()) == 2
        alert = client.get("/api/alert-state").json()
        assert alert["collecting"] is True
        assert alert["active_level"] == "red"
        assert {device["account_id"] for device in alert["devices"]} == {second_id}
        assert [device["device_serial"] for device in alert["devices"] if device["level"] == "red"] == ["SOCK-B"]


@pytest.mark.asyncio
async def test_desktop_relink_after_disconnect_restores_password_and_region(tmp_path, fake_owlet_clients):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    auth = AuthStore(db_path)
    app = create_app(
        store=store,
        settings=_test_settings(desktop_mode=True, database_path=db_path),
        auth_store=auth,
    )

    with client_for(app) as client:
        linked = client.post(
            "/api/accounts", json={"email": "sock@owlet.test", "password": "pw", "region": "world"}
        )
        assert linked.status_code == 200
        account_id = linked.json()["account"]["id"]
        assert (await store.get_account(account_id))["owlet_password"] == "pw"
        assert len(app.state.collectors) == 1
        first_poller = app.state.collectors.get(account_id).poller
        assert first_poller.is_running
        assert client.post(f"/api/accounts/{account_id}/disconnect").status_code == 200
        assert not first_poller.is_running
        assert client.get("/api/alert-state").json()["collecting"] is False
        assert (await store.get_account(account_id))["owlet_password"] is None
        relinked = client.post(
            "/api/accounts", json={"email": "sock@owlet.test", "password": "pw2", "region": "europe"}
        )
        assert relinked.status_code == 200
        assert relinked.json()["account"]["id"] == account_id
        assert len(app.state.collectors) == 1
        restarted = app.state.collectors.get(account_id).poller
        assert restarted is not first_poller and restarted.account_id == account_id
        assert restarted.is_running
        assert client.get("/api/alert-state").json()["collecting"] is True

    account = await store.get_account(account_id)
    assert account["owlet_password"] == "pw2"
    assert account["region"] == "europe"


@pytest.mark.asyncio
async def test_server_relink_never_stores_password(tmp_path, fake_owlet_clients):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    _, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        linked = client.post(
            "/api/accounts", json={"email": "sock@owlet.test", "password": "pw", "region": "world"}
        )
        assert linked.status_code == 200
        account_id = linked.json()["account"]["id"]
        assert (await store.get_account(account_id))["owlet_password"] is None
        assert client.post(f"/api/accounts/{account_id}/disconnect").status_code == 200
        relinked = client.post(
            "/api/accounts", json={"email": "sock@owlet.test", "password": "pw2", "region": "europe"}
        )
        assert relinked.status_code == 200
        assert relinked.json()["account"]["id"] == account_id

    account = await store.get_account(account_id)
    assert account["owlet_password"] is None
    assert account["region"] == "europe"


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True], ids=["unlink", "disconnect"])
async def test_unlink_closes_the_owlet_client(tmp_path, fake_owlet_clients, disconnect):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    _, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=True, auth_store=auth)

    with client_for(app, session) as client:
        linked = client.post("/api/accounts", json={"email": "sock@owlet.test", "password": "pw"})
        assert linked.status_code == 200
        account_id = linked.json()["account"]["id"]
        poller = app.state.collectors.get(account_id).poller
        if disconnect:
            removed = client.post(f"/api/accounts/{account_id}/disconnect")
        else:
            removed = client.delete(f"/api/accounts/{account_id}")
        assert removed.status_code == 200
        assert not poller.is_running
        assert fake_owlet_clients[0].closed is True
        assert not app.state.collectors

    assert fake_owlet_clients[0].close_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("linked_at_boot", [False, True], ids=["linked", "boot"])
async def test_shutdown_stops_pollers_and_closes_clients(tmp_path, fake_owlet_clients, linked_at_boot):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    if linked_at_boot:
        account = await store.create_account(
            email="sock@owlet.test", refresh_token="ref", user_id=user["id"],
        )
    app = create_app(store=store, settings=_test_settings(), start_poller=True, auth_store=auth)

    with client_for(app, session) as client:
        if not linked_at_boot:
            linked = client.post("/api/accounts", json={"email": "sock@owlet.test", "password": "pw"})
            assert linked.status_code == 200
            account = linked.json()["account"]
        assert len(app.state.collectors) == 1
        entry = app.state.collectors.get(account["id"])
        poller = entry.poller
        assert entry.client is fake_owlet_clients[0]
        assert fake_owlet_clients[0].closed is False
        assert poller.is_running

    assert not poller.is_running
    assert fake_owlet_clients[0].closed is True
    assert fake_owlet_clients[0].close_calls == 1
    assert not app.state.collectors


@pytest.mark.asyncio
async def test_shutdown_closes_client_after_bounded_poller_drain(tmp_path, fake_owlet_clients, monkeypatch):
    from app import poller as poller_module

    read_started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    client_closed = asyncio.Event()
    read_finished = asyncio.Event()
    original_close = poller_module.OwletClient.close

    async def read_once(self):
        read_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await client_closed.wait()
            raise
        finally:
            read_finished.set()

    async def close(self):
        assert cancellation_seen.is_set()
        assert not read_finished.is_set()
        await original_close(self)
        client_closed.set()

    monkeypatch.setattr(poller_module.OwletClient, "read_once", read_once)
    monkeypatch.setattr(poller_module.OwletClient, "close", close)
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="sock@owlet.test", refresh_token="ref")
    app = create_app(store=store, settings=_test_settings())

    try:
        async with asyncio.timeout(6):
            async with app.router.lifespan_context(app):
                await read_started.wait()
                assert app.state.collectors.get(account["id"]).poller.is_running
            await read_finished.wait()
    finally:
        client_closed.set()

    assert not app.state.collectors
    assert fake_owlet_clients[0].close_calls == 1


@pytest.mark.asyncio
async def test_feed_events_carry_method_and_amounts(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    await store.create_account(email="sock@x.y", user_id=user["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        bottle = client.post("/api/events", json={
            "kind": "Feeding", "method": "bottle", "amount_ml": 118.3,
        }).json()["event"]
        nursing = client.post("/api/events", json={
            "kind": "Feeding", "method": "nursing", "duration_min": 15,
        }).json()["event"]
        solids = client.post("/api/events", json={
            "kind": "Feeding", "method": "solids", "note": "oatmeal",
        }).json()["event"]
        # junk values are dropped, not stored
        junk = client.post("/api/events", json={
            "kind": "Feeding", "method": "psychic", "amount_ml": 9000, "duration_min": -5,
        }).json()["event"]
        listed = client.get("/api/events?hours=24").json()["events"]

    assert bottle["method"] == "bottle" and bottle["amount_ml"] == 118.3
    assert nursing["method"] == "nursing" and nursing["duration_min"] == 15
    assert solids["method"] == "solids" and solids["note"] == "oatmeal"
    assert junk["method"] == "" and junk["amount_ml"] is None and junk["duration_min"] is None
    by_id = {e["id"]: e for e in listed}
    assert by_id[bottle["id"]]["amount_ml"] == 118.3
    assert by_id[nursing["id"]]["duration_min"] == 15


@pytest.mark.asyncio
async def test_notifications_read_tracking(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    account_id = await _default_account_id(store)
    await store.insert_reading(
        normalize_reading(
            {
                "heart_rate": 120,
                "oxygen_saturation": 95,
                "battery": 82,
                "last_updated": "2026-07-02T01:00:00Z",
                "low_oxygen_alert": True,
            },
            "AC123",
        ),
        account_id=account_id,
    )
    auth = AuthStore(db_path)
    user, session = await make_user(auth, "owner@example.test")
    other, other_session = await make_user(auth, "other@example.test")
    await store.create_account(email="other@x.y", user_id=other["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        listed = client.get("/api/notifications?hours=8760").json()
        widget = client.get("/api/widget?hours=1").json()
        assert listed["unread_total"] == listed["total"] > 0
        assert all(item["read_at"] is None and item["id"] for item in listed["items"])
        assert widget["unread_notifications"] == listed["unread_total"]
        assert widget["latest_notification"]["read_at"] is None

        # another user marking read must not touch this account's notifications
        with client_for(app, other_session) as other_client:
            assert other_client.post("/api/notifications/read").json()["marked"] == 0
        still = client.get("/api/notifications?hours=8760").json()
        assert still["unread_total"] == listed["unread_total"]

        marked = client.post("/api/notifications/read").json()
        assert marked["ok"] is True and marked["marked"] == listed["unread_total"]
        after = client.get("/api/notifications?hours=8760").json()
        assert after["unread_total"] == 0
        assert all(item["read_at"] for item in after["items"])
        assert client.get("/api/widget?hours=1").json()["unread_notifications"] == 0


@pytest.mark.asyncio
async def test_custom_low_oxygen_alert_fires_once_per_crossing(tmp_path):
    from app.poller import Poller

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="alert@example.test")
    await store.update_account_preferences(
        account["id"], dashboard_preferences={"o2_alert_threshold": 90}
    )
    poller = Poller(store, read_once=None, account_id=account["id"], alert_monitor=AlertMonitor())
    start = datetime(2026, 7, 13, 1, 0, 0, tzinfo=UTC)
    poller._wall_clock = lambda: start.timestamp() + 15

    def reading(o2, ts):
        return normalize_reading(
            {"heart_rate": 120, "oxygen_saturation": o2, "battery": 80, "last_updated": ts},
            "AC123",
        )

    await poller._check_custom_alert(reading(95, "2026-07-13T01:00:00Z"))
    await poller._check_custom_alert(reading(89, "2026-07-13T01:00:05Z"))  # crossing -> alert
    await poller._check_custom_alert(reading(88, "2026-07-13T01:00:10Z"))  # still low -> no repeat
    notifications = await store.get_notifications(hours=None, account_ids=[account["id"]])
    customs = [n for n in notifications["items"] if n["event_type"] == "custom_low_oxygen"]
    assert len(customs) == 1
    assert customs[0]["severity"] == "critical"
    assert "89%" in customs[0]["title"]
    assert "90% alert level" in customs[0]["message"]

    # threshold preference round-trips through the PATCH whitelist
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    owned = await store.create_account(email="mine@x.y", user_id=user["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    with client_for(app, session) as client:
        updated = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {"o2_alert_threshold": 88}},
        ).json()["account"]
        assert updated["dashboard_preferences"]["o2_alert_threshold"] == 88
        cleared = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {"o2_alert_threshold": None}},
        ).json()["account"]
        assert cleared["dashboard_preferences"].get("o2_alert_threshold") is None
        rejected = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {"o2_alert_threshold": 40}},
        ).json()["account"]
        assert rejected["dashboard_preferences"].get("o2_alert_threshold") is None


@pytest.mark.asyncio
async def test_custom_alert_fires_for_a_dip_that_started_inside_the_rate_limit(tmp_path):
    from app.poller import Poller

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="alert@example.test")
    await store.update_account_preferences(
        account["id"], dashboard_preferences={"o2_alert_threshold": 90}
    )
    poller = Poller(store, read_once=None, account_id=account["id"], alert_monitor=AlertMonitor())
    clock = [0.0]
    poller._clock = lambda: clock[0]
    start = datetime(2026, 7, 13, tzinfo=UTC)
    poller._wall_clock = lambda: start.timestamp() + clock[0]

    steps = [
        (0, 95, 0), (0, 89, 1), (60, 95, 1), (120, 89, 1),
        (300, 88, 1), (601, 88, 2), (1202, 88, 2),
    ]
    for tick, (elapsed, o2, expected) in enumerate(steps):
        clock[0] = elapsed
        reading = normalize_reading(
            {
                "heart_rate": 120, "oxygen_saturation": o2, "battery": 80,
                "last_updated": (start + timedelta(seconds=elapsed, microseconds=tick)).isoformat(),
            },
            "AC123",
        )
        await poller._check_custom_alert(reading)
        notifications = await store.get_notifications(hours=None, account_ids=[account["id"]])
        customs = [n for n in notifications["items"] if n["event_type"] == "custom_low_oxygen"]
        assert len(customs) == expected, f"t={elapsed}, O2={o2}"


@pytest.mark.asyncio
async def test_custom_alert_recovery_cancels_a_pending_dip(tmp_path):
    from app.poller import Poller

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="alert@example.test")
    await store.update_account_preferences(
        account["id"], dashboard_preferences={"o2_alert_threshold": 90}
    )
    poller = Poller(store, read_once=None, account_id=account["id"], alert_monitor=AlertMonitor())
    clock = [0.0]
    poller._clock = lambda: clock[0]
    start = datetime(2026, 7, 13, tzinfo=UTC)
    poller._wall_clock = lambda: start.timestamp() + clock[0]

    steps = [
        (0, 95, 0), (0, 89, 1), (60, 95, 1), (120, 89, 1),
        (180, 95, 1), (700, 95, 1), (800, 89, 2),
    ]
    for tick, (elapsed, o2, expected) in enumerate(steps):
        clock[0] = elapsed
        reading = normalize_reading(
            {
                "heart_rate": 120, "oxygen_saturation": o2, "battery": 80,
                "last_updated": (start + timedelta(seconds=elapsed, microseconds=tick)).isoformat(),
            },
            "AC123",
        )
        await poller._check_custom_alert(reading)
        notifications = await store.get_notifications(hours=None, account_ids=[account["id"]])
        customs = [n for n in notifications["items"] if n["event_type"] == "custom_low_oxygen"]
        assert len(customs) == expected, f"t={elapsed}, O2={o2}"


@pytest.mark.asyncio
async def test_custom_alert_state_is_per_sock(tmp_path):
    from app.poller import Poller

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="alert@example.test")
    await store.update_account_preferences(
        account["id"], dashboard_preferences={"o2_alert_threshold": 90}
    )
    poller = Poller(store, read_once=None, account_id=account["id"], alert_monitor=AlertMonitor())
    clock = [0.0]
    poller._clock = lambda: clock[0]
    start = datetime(2026, 7, 13, tzinfo=UTC)
    poller._wall_clock = lambda: start.timestamp() + clock[0]

    steps = [
        (0, "A", 95, 0), (0, "A", 89, 1), (10, "B", 89, 2),
        (601, "A", 88, 2), (611, "B", 88, 2),
    ]
    for tick, (elapsed, serial, o2, expected) in enumerate(steps):
        clock[0] = elapsed
        reading = normalize_reading(
            {
                "heart_rate": 120, "oxygen_saturation": o2, "battery": 80,
                "last_updated": (start + timedelta(seconds=elapsed, microseconds=tick)).isoformat(),
            },
            serial,
        )
        await poller._check_custom_alert(reading)
        notifications = await store.get_notifications(hours=None, account_ids=[account["id"]])
        customs = [n for n in notifications["items"] if n["event_type"] == "custom_low_oxygen"]
        assert len(customs) == expected, f"t={elapsed}, serial={serial}"
    assert {n["device_serial"] for n in customs} == {"A", "B"}


@pytest.mark.asyncio
async def test_night_and_readiness_preferences_whitelist(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    owned = await store.create_account(email="mine@x.y", user_id=user["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    with client_for(app, session) as client:
        updated = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {
                "night_start": "20:30",
                "night_end": "06:00",
                "readiness_report_time": "18:45",
                "tz_offset_minutes": -300,
            }},
        ).json()["account"]
        prefs = updated["dashboard_preferences"]
        assert prefs["night_start"] == "20:30"
        assert prefs["night_end"] == "06:00"
        assert prefs["readiness_report_time"] == "18:45"
        assert prefs["tz_offset_minutes"] == -300

        cleared = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {"readiness_report_time": None}},
        ).json()["account"]
        assert cleared["dashboard_preferences"].get("readiness_report_time") is None

        garbage = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {
                "night_start": "25:99",
                "night_end": "not a clock",
                "readiness_report_time": "7pm",
                "tz_offset_minutes": 99999,
            }},
        ).json()["account"]
        prefs = garbage["dashboard_preferences"]
        assert prefs["night_start"] == "20:30"       # bad values leave prior setting alone
        assert prefs["night_end"] == "06:00"
        assert prefs.get("readiness_report_time") is None
        assert prefs["tz_offset_minutes"] == -300


@pytest.mark.asyncio
async def test_new_vitals_fields_round_trip_and_snapshot(tmp_path):
    from app.store import slim_raw

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account_id = await _default_account_id(store)
    rtv = ('{"ox":97,"hr":140,"mv":12,"st":33,"bat":76,"btt":832,"chg":1,'
           '"rsi":64,"ss":8,"mvb":18,"oxta":96,"alrt":0}')
    payload = {
        "last_updated": "2026-07-14T02:00:00Z",
        "heart_rate": 140,
        "oxygen_saturation": 97,
        "battery": 76,
        "battery_minutes": 832,
        "movement": 12,
        "movement_bucket": 18,
        "oxygen_10_av": 96,
        "signal_strength": 64,
        "charging": 1,
        "sleep_state": 8,
        "REAL_TIME_VITALS": {"type": "Property", "base_type": "string",
                             "display_name": "Real-Time Vitals", "value": rtv},
        "oem_sock_version": {"type": "Property", "value": '{"version":"2.10.8"}'},
        "CONFIG_STATUS": {"type": "Property", "value": '{"smac":"AA11","bmac":"BB22"}'},
    }
    await store.insert_reading(normalize_reading(payload, "AC123"), account_id=account_id)

    rows = await store.get_readings(hours=24, account_ids=[account_id])
    row = rows[0]
    assert row.battery_minutes == 832
    assert row.movement_bucket == 18
    assert row.oxygen_10_av == 96
    assert row.signal_strength == 64
    assert row.charging is True
    # analysis path carries the same columns
    analysis = await store.get_analysis_readings(hours=24, account_ids=[account_id])
    assert analysis[0].signal_strength == 64 and analysis[0].charging is True

    # raw was slimmed but the vitals value string survives and re-normalizes
    assert "oem_sock_version" not in row.raw
    recovered = normalize_reading(row.raw | {"last_updated": "2026-07-14T02:00:00Z"}, "AC123")
    assert recovered.heart_rate == 140 and recovered.oxygen_saturation == 97
    assert recovered.movement_bucket == 18 and recovered.charging is True

    # the static envelope landed in the snapshot, once
    snapshot = await store.get_device_snapshot(account_ids=[account_id])
    assert snapshot is not None
    assert snapshot["payload"]["oem_sock_version"]["value"] == '{"version":"2.10.8"}'

    # oxta sentinel 255 = "no smoothed reading yet"
    assert normalize_reading({"oxygen_10_av": 255}, "AC123").oxygen_10_av is None
    # slim_raw keeps flags out of a full payload
    slim = slim_raw(payload | {"alerts_mask": 16, "sock_off": True})
    assert set(slim) == {"REAL_TIME_VITALS", "alerts_mask", "sock_off"}


@pytest.mark.asyncio
async def test_timezone_and_display_preferences_whitelist(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    owned = await store.create_account(email="mine@x.y", user_id=user["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    with client_for(app, session) as client:
        updated = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {
                "timezone": "America/Chicago",
                "movement_source": "bucket",
                "o2_display": "smoothed",
            }},
        ).json()["account"]
        prefs = updated["dashboard_preferences"]
        assert prefs["timezone"] == "America/Chicago"
        assert prefs["movement_source"] == "bucket"
        assert prefs["o2_display"] == "smoothed"

        garbage = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {
                "timezone": "Mars/Olympus_Mons",
                "movement_source": "psychic",
                "o2_display": 42,
            }},
        ).json()["account"]
        prefs = garbage["dashboard_preferences"]
        assert prefs["timezone"] == "America/Chicago"     # junk leaves prior values alone
        assert prefs["movement_source"] == "bucket"
        assert prefs["o2_display"] == "smoothed"

        cleared = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {"timezone": None}},
        ).json()["account"]
        assert cleared["dashboard_preferences"].get("timezone") is None


@pytest.mark.asyncio
async def test_birth_date_preference_whitelist(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    owned = await store.create_account(email="mine@x.y", user_id=user["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    future = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
    with client_for(app, session) as client:
        set_ok = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {"birth_date": "2026-05-01"}},
        ).json()["account"]
        assert set_ok["dashboard_preferences"]["birth_date"] == "2026-05-01"

        # future dates, junk, and absurdly old dates are rejected (prior value kept)
        for bad in (future, "not-a-date", "1990-01-01", "2026-13-40"):
            kept = client.patch(
                f"/api/accounts/{owned['id']}",
                json={"dashboard_preferences": {"birth_date": bad}},
            ).json()["account"]
            assert kept["dashboard_preferences"]["birth_date"] == "2026-05-01"

        cleared = client.patch(
            f"/api/accounts/{owned['id']}",
            json={"dashboard_preferences": {"birth_date": None}},
        ).json()["account"]
        assert cleared["dashboard_preferences"].get("birth_date") is None


@pytest.mark.asyncio
async def test_readiness_report_fires_once_and_summarizes_day(tmp_path):
    from app.poller import Poller

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="prep@example.test")

    # Pin "local" time to roughly noon so the report window never straddles
    # midnight regardless of when the test runs.
    now_utc = datetime.now(UTC)
    offset = max(-840, min(840, 12 * 60 - (now_utc.hour * 60 + now_utc.minute)))
    local_now = now_utc.astimezone(timezone(timedelta(minutes=offset)))
    report_time = (local_now - timedelta(minutes=30)).strftime("%H:%M")
    await store.update_account_preferences(
        account["id"],
        dashboard_preferences={
            "readiness_report_time": report_time,
            "tz_offset_minutes": offset,
        },
    )

    def reading(state, minutes_ago):
        ts = (now_utc - timedelta(minutes=minutes_ago)).isoformat()
        return normalize_reading(
            {"heart_rate": 120, "oxygen_saturation": 96, "battery": 80,
             "sleep_state": state, "last_updated": ts},
            "AC123",
        )

    # 40m awake, a 20m nap, 10m awake — all within today's day window.
    for minutes_ago in range(70, 30, -1):
        await store.insert_reading(reading(1, minutes_ago), account_id=account["id"])
    for minutes_ago in range(30, 10, -1):
        await store.insert_reading(reading(8, minutes_ago), account_id=account["id"])
    for minutes_ago in range(10, 0, -1):
        await store.insert_reading(reading(1, minutes_ago), account_id=account["id"])
    await store.create_care_event(
        account_id=account["id"], at=now_utc - timedelta(minutes=45), kind="Feeding"
    )

    poller = Poller(store, read_once=None, account_id=account["id"], alert_monitor=AlertMonitor())
    await poller._maybe_send_readiness()
    await poller._maybe_send_readiness()   # same scheduled moment -> no repeat
    poller._last_readiness_key = None      # a restart mustn't re-fire either
    await poller._maybe_send_readiness()

    notifications = await store.get_notifications(hours=None, account_ids=[account["id"]])
    reports = [n for n in notifications["items"] if n["event_type"] == "night_readiness"]
    assert len(reports) == 1
    assert reports[0]["severity"] == "info"
    assert "awake today" in reports[0]["title"]
    assert "1 nap" in reports[0]["message"]
    assert "1 feed logged" in reports[0]["message"]


@pytest.mark.asyncio
async def test_reading_limit_keeps_newest_rows(tmp_path):
    """A window holding more rows than the limit must drop the OLDEST, not
    today — an ASC limit zeroed every rollup widget on 5s-cadence instances."""
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account_id = await _default_account_id(store)
    for minute in range(10):
        await _seed_reading(store, f"2026-07-02T01:{minute:02d}:00Z", hr=100 + minute, spo2=95)

    analysis = await store.get_analysis_readings(hours=24, limit=4, account_ids=[account_id])
    assert [r.heart_rate for r in analysis] == [106, 107, 108, 109]   # newest 4, ascending

    full = await store.get_readings(hours=24, limit=4, account_ids=[account_id])
    assert [r.heart_rate for r in full] == [106, 107, 108, 109]


@pytest.mark.asyncio
async def test_readings_window_returns_precise_slice(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    for minute in range(0, 60, 5):
        await _seed_reading(store, f"2026-07-02T01:{minute:02d}:00Z", hr=120 + minute, spo2=95)
    auth = AuthStore(db_path)
    user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        rows = client.get("/api/readings/window?around=2026-07-02T01:30:00Z&span=20").json()
        bad = client.get("/api/readings/window?around=not-a-time&span=20")

    times = [row["recorded_at"] for row in rows]
    assert times == [
        "2026-07-02T01:20:00Z",
        "2026-07-02T01:25:00Z",
        "2026-07-02T01:30:00Z",
        "2026-07-02T01:35:00Z",
    ]
    assert bad.status_code == 400


@pytest.mark.asyncio
async def test_o2_thresholds_resolve_with_defaults_and_stay_ordered():
    from app.analytics import DEFAULT_O2_CRITICAL, DEFAULT_O2_WARN, resolve_o2_thresholds

    defaults = (DEFAULT_O2_WARN, DEFAULT_O2_CRITICAL)
    assert resolve_o2_thresholds(None) == defaults
    assert resolve_o2_thresholds({}) == defaults
    assert resolve_o2_thresholds({"o2_warn_threshold": "nonsense"}) == defaults
    assert resolve_o2_thresholds({"o2_warn_threshold": 200}) == defaults  # out of range
    # honoured when sane
    assert resolve_o2_thresholds({"o2_warn_threshold": 94, "o2_critical_threshold": 88}) == (94, 88)
    # an inverted pair must never paint every reading red
    assert resolve_o2_thresholds({"o2_warn_threshold": 90, "o2_critical_threshold": 93}) == (90, 89)


@pytest.mark.asyncio
async def test_o2_threshold_prefs_round_trip_and_retint_rollups(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, "owner@example.test")
    account = await store.create_account(email="sock@x.y", user_id=user["id"])
    # one reading at 91%: fine under the default 90 bound, "low" once warn moves to 93
    await _seed_reading(store, "2026-07-02T01:00:00Z", spo2=91, account_id=account["id"])
    await _seed_reading(store, "2026-07-02T01:05:00Z", spo2=91, account_id=account["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)

    with client_for(app, session) as client:
        before = client.get("/api/rollups?bucket=hour").json()["rollups"]
        assert sum(r["low_oxygen_seconds"] for r in before) == 0

        saved = client.patch(
            f"/api/accounts/{account['id']}",
            json={"dashboard_preferences": {"o2_warn_threshold": 93, "o2_critical_threshold": 88}},
        ).json()["account"]["dashboard_preferences"]
        assert saved["o2_warn_threshold"] == 93 and saved["o2_critical_threshold"] == 88

        # the same readings now count as low, and the cache must not serve stale counts
        after = client.get("/api/rollups?bucket=hour").json()["rollups"]
        assert sum(r["low_oxygen_seconds"] for r in after) > 0

        # out-of-range values are rejected rather than stored
        rejected = client.patch(
            f"/api/accounts/{account['id']}",
            json={"dashboard_preferences": {"o2_warn_threshold": 400}},
        ).json()["account"]["dashboard_preferences"]
        assert rejected["o2_warn_threshold"] == 93


@pytest.mark.asyncio
async def test_poller_stop_is_bounded_when_read_hangs():
    """Logging out / unlinking calls poller.stop(); if the poll loop is mid-flight
    on a wedged Owlet request, stop() must still return promptly rather than hang
    the HTTP request behind it (which stranded a real user on 'Logging out…')."""
    import asyncio
    import time

    from app.poller import Poller

    started = asyncio.Event()

    async def slow_read():
        started.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                await asyncio.sleep(3.0)
            except asyncio.CancelledError:
                if time.monotonic() >= deadline:
                    raise
        raise asyncio.CancelledError

    class _Store:
        async def insert_reading(self, *a, **k):
            return None

    poller = Poller(store=_Store(), read_once=slow_read, interval_seconds=5, account_id=1, alert_monitor=AlertMonitor())
    poller.start()
    await started.wait()

    began = time.monotonic()
    await poller.stop(drain_timeout=1.0)
    elapsed = time.monotonic() - began
    assert elapsed < 1.6, f"stop() blocked {elapsed:.2f}s — not bounded"

    # let the shielded task unwind so it doesn't leak into other tests
    await asyncio.sleep(2.5)


# ---- /api/widget-series ----------------------------------------------------------


def _ago(now: datetime | None = None, **delta) -> str:
    return ((now or datetime.now(UTC)) - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _series_setup(tmp_path, email="owner@example.test"):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    auth = AuthStore(store.db_path)
    user, session = await make_user(auth, email)
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    return store, auth, user, session, app


@pytest.mark.asyncio
async def test_widget_series_requires_login(tmp_path):
    *_, app = await _series_setup(tmp_path)
    with client_for(app) as client:
        assert client.get("/api/widget-series").status_code == 401


@pytest.mark.asyncio
async def test_widget_series_window_order_format_and_skips(tmp_path):
    store, _, user, session, app = await _series_setup(tmp_path)
    account = await store.create_account(email="sock@x.y", user_id=user["id"])
    aid = account["id"]
    await _seed_reading(store, _ago(minutes=20), spo2=91, account_id=aid)  # outside window
    await _seed_reading(store, _ago(minutes=8), spo2=95, account_id=aid)
    await _seed_reading(store, _ago(minutes=6), spo2=0, account_id=aid)  # sock off
    await _seed_reading(store, _ago(minutes=4), spo2=None, account_id=aid)
    await _seed_reading(store, _ago(minutes=2), spo2=97, account_id=aid)
    await _seed_reading(store, _ago(minutes=3), spo2=96, account_id=aid, device_serial="OTHER")

    with client_for(app, session) as client:
        body = client.get("/api/widget-series?minutes=10").json()
    assert body["device_serial"] == "AC123"
    assert [p["spo2"] for p in body["points"]] == [95, 97]
    assert all(isinstance(p["spo2"], int) for p in body["points"])
    times = [p["t"] for p in body["points"]]
    assert times == sorted(times)
    assert all(t.endswith("Z") and len(t) == 20 for t in times)
    assert set(body) == {"device_serial", "warn_threshold", "critical_threshold", "points", "sleep"}


@pytest.mark.asyncio
async def test_widget_series_minutes_default_and_clamping(tmp_path):
    store, _, user, session, app = await _series_setup(tmp_path)
    account = await store.create_account(email="sock@x.y", user_id=user["id"])
    for m in (0.5, 5, 30, 59, 90):
        await _seed_reading(store, _ago(minutes=m), account_id=account["id"], spo2=95)

    def count(client, query):
        return len(client.get(f"/api/widget-series{query}").json()["points"])

    with client_for(app, session) as client:
        assert count(client, "") == 2  # default 10 minutes
        assert count(client, "?minutes=0") == 1  # clamped to 1
        assert count(client, "?minutes=-5") == 1
        assert count(client, "?minutes=500") == 4  # clamped to 60
        assert client.get("/api/widget-series?minutes=abc").status_code == 422


@pytest.mark.asyncio
async def test_widget_series_prefers_alerting_device_then_most_recent(tmp_path):
    import time

    from app.models import OwletReading

    store, _, user, session, app = await _series_setup(tmp_path)
    account = await store.create_account(email="sock@x.y", user_id=user["id"])
    aid = account["id"]
    await _seed_reading(store, _ago(minutes=5), spo2=80, device_serial="ALERTING", account_id=aid)
    await _seed_reading(store, _ago(minutes=1), spo2=97, device_serial="FRESH", account_id=aid)

    with client_for(app, session) as client:
        # Nothing alerting: the most recently reporting device.
        assert client.get("/api/widget-series").json()["device_serial"] == "FRESH"

        now = datetime.now(UTC)
        for i in range(3):
            app.state.alert_monitor.observe(
                aid, "Baby",
                OwletReading(device_serial="ALERTING", recorded_at=now + timedelta(seconds=i),
                             oxygen_saturation=80, heart_rate=130),
                90, 86, time.time(),
            )
        before = client.get("/api/alert-state").json()
        assert before["level"] == "red"
        body = client.get("/api/widget-series").json()
        after = client.get("/api/alert-state").json()
    assert body["device_serial"] == "ALERTING"
    assert [p["spo2"] for p in body["points"]] == [80]
    # read-only: no snooze / ack side effects
    assert (before["snoozed"], before["acknowledged"]) == (False, False)
    assert (after["snoozed"], after["acknowledged"]) == (False, False)


@pytest.mark.asyncio
async def test_widget_series_ignores_test_alert_device(tmp_path):
    store, _, user, session, app = await _series_setup(tmp_path)
    account = await store.create_account(email="sock@x.y", user_id=user["id"])
    await _seed_reading(store, _ago(minutes=1), spo2=97, account_id=account["id"])
    with client_for(app, session) as client:
        assert client.post("/api/alert/test", json={"level": "red", "seconds": 60}).status_code == 200
        body = client.get("/api/widget-series").json()
    assert body["device_serial"] == "AC123"


@pytest.mark.asyncio
async def test_widget_series_thresholds_come_from_chosen_account(tmp_path):
    store, _, user, session, app = await _series_setup(tmp_path)
    a = await store.create_account(email="a@x.y", user_id=user["id"])
    b = await store.create_account(email="b@x.y", user_id=user["id"])
    await _seed_reading(store, _ago(minutes=5), spo2=97, device_serial="DEVA", account_id=a["id"])
    await _seed_reading(store, _ago(minutes=1), spo2=97, device_serial="DEVB", account_id=b["id"])

    with client_for(app, session) as client:
        client.patch(
            f"/api/accounts/{a['id']}",
            json={"dashboard_preferences": {"o2_warn_threshold": 94, "o2_critical_threshold": 88}},
        )
        client.patch(
            f"/api/accounts/{b['id']}",
            json={"dashboard_preferences": {"o2_warn_threshold": 92, "o2_critical_threshold": 85}},
        )
        body = client.get("/api/widget-series").json()
    assert body["device_serial"] == "DEVB"
    assert (body["warn_threshold"], body["critical_threshold"]) == (92, 85)


@pytest.mark.asyncio
async def test_widget_series_no_readings_returns_defaults(tmp_path):
    from app.analytics import DEFAULT_O2_CRITICAL, DEFAULT_O2_WARN

    store, _, user, session, app = await _series_setup(tmp_path)
    await store.create_account(email="sock@x.y", user_id=user["id"])
    with client_for(app, session) as client:
        body = client.get("/api/widget-series").json()
    assert body == {
        "device_serial": None,
        "warn_threshold": DEFAULT_O2_WARN,
        "critical_threshold": DEFAULT_O2_CRITICAL,
        "points": [],
        "sleep": None,
    }


@pytest.mark.asyncio
async def test_widget_series_is_user_scoped(tmp_path):
    store, auth, alice, alice_session, app = await _series_setup(tmp_path, "alice@example.test")
    bob, bob_session = await make_user(auth, "bob@example.test")
    alice_acct = await store.create_account(email="a@x.y", user_id=alice["id"])
    bob_acct = await store.create_account(email="b@x.y", user_id=bob["id"])
    await _seed_reading(store, _ago(minutes=1), spo2=91, device_serial="ALICE1", account_id=alice_acct["id"])
    await _seed_reading(store, _ago(minutes=1), spo2=99, device_serial="BOB1", account_id=bob_acct["id"])

    with client_for(app, alice_session) as a, client_for(app, bob_session) as b:
        sa = a.get("/api/widget-series").json()
        sb = b.get("/api/widget-series").json()
    assert (sa["device_serial"], [p["spo2"] for p in sa["points"]]) == ("ALICE1", [91])
    assert (sb["device_serial"], [p["spo2"] for p in sb["points"]]) == ("BOB1", [99])


# ---- /api/widget-series: sleep timer ------------------------------------------------


async def _seed_raw(store, timestamp, account_id, device_serial="AC123", **raw):
    values = {
        "heart_rate": 120, "oxygen_saturation": 97, "sleep_state": 8,
        "last_updated": timestamp, "battery": 100,
    }
    values.update(raw)
    await store.insert_reading(normalize_reading(values, device_serial), account_id=account_id)


async def _sleep_setup(tmp_path):
    store, _, user, session, app = await _series_setup(tmp_path)
    account = await store.create_account(email="sock@x.y", user_id=user["id"])
    return store, session, app, account["id"]


def _sleep_of(app, session):
    with client_for(app, session) as client:
        return client.get("/api/widget-series?minutes=10").json()


@pytest.mark.asyncio
async def test_widget_sleep_asleep_run_starts_at_earliest_reading_of_the_run(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=50), aid, sleep_state=8)   # an earlier, separate run
    await _seed_raw(store, _ago(now, minutes=45), aid, sleep_state=1)   # awake ends it
    start = _ago(now, minutes=40)
    await _seed_raw(store, start, aid, sleep_state=8)
    for m, st in ((30, 15), (20, 15), (11, 8), (5, 8)):            # light and deep both count
        await _seed_raw(store, _ago(now, minutes=m), aid, sleep_state=st)
    await _seed_raw(store, _ago(now, seconds=10), aid, sleep_state="8")
    body = _sleep_of(app, session)
    assert body["sleep"] == {"state": "asleep", "since": start}
    assert body["device_serial"] == "AC123"


@pytest.mark.asyncio
async def test_widget_sleep_awake(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=30), aid, sleep_state=15)
    start = _ago(now, minutes=12)
    await _seed_raw(store, start, aid, sleep_state=1)
    await _seed_raw(store, _ago(now, minutes=6), aid, sleep_state=1)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=1)
    assert _sleep_of(app, session)["sleep"] == {"state": "awake", "since": start}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [0, None, 3])
async def test_widget_sleep_unknown_state_is_null(tmp_path, state):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=5), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=state)
    body = _sleep_of(app, session)
    assert body["sleep"] is None
    assert body["device_serial"] == "AC123"


@pytest.mark.asyncio
async def test_widget_sleep_stale_latest_reading_is_null_using_account_timeout(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=20), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, seconds=90), aid, sleep_state=8)
    body = _sleep_of(app, session)
    assert body["sleep"] is None                        # default 60 s
    assert [p["spo2"] for p in body["points"]] == [97]  # the rest is unchanged
    # A longer configured stale timeout (alert_stale_seconds) keeps it.
    with client_for(app, session) as client:
        r = client.patch(f"/api/accounts/{aid}", json={"dashboard_preferences": {"alert_stale_seconds": 120}})
        assert r.status_code == 200, r.text
    assert _sleep_of(app, session)["sleep"]["state"] == "asleep"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        {"oxygen_saturation": 0, "heart_rate": 0},   # sock off: zero vitals
        {"sock_off": 1},                             # sock-off flag with old vitals
        {"charging": 1},
    ],
)
async def test_widget_sleep_sock_off_or_charging_is_null(tmp_path, raw):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=10), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=8, **raw)
    assert _sleep_of(app, session)["sleep"] is None


@pytest.mark.asyncio
async def test_widget_sleep_run_ends_at_a_charging_row_or_a_long_gap(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=60), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, minutes=55), aid, sleep_state=8, charging=1)
    after_charge = _ago(now, minutes=50)
    await _seed_raw(store, after_charge, aid, sleep_state=8)
    await _seed_raw(store, _ago(now, minutes=42), aid, sleep_state=8)
    newest = _ago(now, seconds=5)
    await _seed_raw(store, newest, aid, sleep_state=8)   # 42 min of silence before it
    assert _sleep_of(app, session)["sleep"] == {"state": "asleep", "since": newest}
    for m in (33, 24, 15, 6):                            # fill the gap: one run again
        await _seed_raw(store, _ago(now, minutes=m), aid, sleep_state=8)
    assert _sleep_of(app, session)["sleep"] == {"state": "asleep", "since": after_charge}


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [{"sock_disconnected": 1}, {"vitals_frozen": 1}])
async def test_widget_sleep_run_ends_at_disconnect_or_frozen_row(tmp_path, flag):
    """The flagged row still carries the last non-zero vitals (Audit B's
    replay), so only its flags show the sock stopped measuring."""
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=30), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, minutes=20), aid, sleep_state=8, **flag)
    resumed = _ago(now, minutes=10)
    await _seed_raw(store, resumed, aid, sleep_state=8)
    await _seed_raw(store, _ago(now, minutes=5), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=8)
    assert _sleep_of(app, session)["sleep"] == {"state": "asleep", "since": resumed}


@pytest.mark.asyncio
async def test_widget_sleep_survives_300s_poll(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await store.update_account_preferences(aid, poll_interval_seconds=300)
    start = _ago(now, minutes=24)
    await _seed_raw(store, start, aid, sleep_state=8)
    for m in (19, 14, 9):
        await _seed_raw(store, _ago(now, minutes=m), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, minutes=4), aid, sleep_state=8)   # older than the 60 s default
    assert _sleep_of(app, session)["sleep"] == {"state": "asleep", "since": start}


@pytest.mark.asyncio
async def test_widget_sleep_is_bounded_to_16_hours(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    for m in range(17 * 60, 0, -8):          # asleep every 8 min for 17 h
        await _seed_raw(store, _ago(now, minutes=m), aid, sleep_state=15)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=15)
    before = datetime.now(UTC) - timedelta(hours=16)
    sleep = _sleep_of(app, session)["sleep"]
    after = datetime.now(UTC) - timedelta(hours=16)
    since = datetime.fromisoformat(sleep["since"].replace("Z", "+00:00"))
    assert sleep["state"] == "asleep"
    assert before - timedelta(seconds=1) <= since <= after


@pytest.mark.asyncio
async def test_widget_sleep_run_just_inside_16_hours_is_not_clipped(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, hours=16, minutes=5), aid, sleep_state=1)
    start = _ago(now, hours=15, minutes=58)
    await _seed_raw(store, start, aid, sleep_state=8)
    for m in range(15 * 60 + 50, 0, -8):
        await _seed_raw(store, _ago(now, minutes=m), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=8)
    assert _sleep_of(app, session)["sleep"] == {"state": "asleep", "since": start}


@pytest.mark.asyncio
async def test_widget_sleep_ignores_the_test_alert_device(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    start = _ago(now, minutes=30)
    await _seed_raw(store, start, aid, sleep_state=8)
    for m in (22, 14, 6):
        await _seed_raw(store, _ago(now, minutes=m), aid, sleep_state=8)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=8)
    with client_for(app, session) as client:
        assert client.post("/api/alert/test", json={"level": "red", "seconds": 60}).status_code == 200
        body = client.get("/api/widget-series").json()
        state = client.get("/api/alert-state").json()
    assert body["device_serial"] == "AC123"
    assert body["sleep"] == {"state": "asleep", "since": start}
    assert state["active_level"] == "red"          # the test alert is untouched


@pytest.mark.asyncio
async def test_widget_sleep_is_read_only_for_alert_state(tmp_path):
    import time

    from app.models import OwletReading

    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=5), aid, sleep_state=8, oxygen_saturation=80)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=8, oxygen_saturation=80)
    now = datetime.now(UTC)
    for i in range(3):
        app.state.alert_monitor.observe(
            aid, "Baby",
            OwletReading(device_serial="AC123", recorded_at=now + timedelta(seconds=i),
                         oxygen_saturation=80, heart_rate=130, sleep_state="8"),
            90, 86, time.time(),
        )
    with client_for(app, session) as client:
        before = client.get("/api/alert-state").json()
        body = client.get("/api/widget-series").json()
        after = client.get("/api/alert-state").json()
    assert body["sleep"]["state"] == "asleep"
    for key in ("level", "active_level", "snoozed", "acknowledged", "awake_event_id"):
        assert before[key] == after[key], key
    assert after["active_level"] == "red"


@pytest.mark.asyncio
async def test_widget_sleep_internal_error_is_null_with_the_rest_intact(tmp_path):
    store, session, app, aid = await _sleep_setup(tmp_path)
    now = datetime.now(UTC)  # one clock for every sample
    await _seed_raw(store, _ago(now, minutes=3), aid, sleep_state=8, oxygen_saturation=95)
    await _seed_raw(store, _ago(now, seconds=5), aid, sleep_state=8, oxygen_saturation=96)
    healthy = _sleep_of(app, session)
    assert healthy["sleep"]["state"] == "asleep"

    async def broken(**_kwargs):
        raise RuntimeError("disk on fire")

    store.get_sleep_state_history = broken
    body = _sleep_of(app, session)
    assert body["sleep"] is None
    assert {k: v for k, v in body.items() if k != "sleep"} == {
        k: v for k, v in healthy.items() if k != "sleep"
    }
    assert [p["spo2"] for p in body["points"]] == [95, 96]


@pytest.mark.asyncio
async def test_custom_alert_ignores_stale_cloud_reading(tmp_path):
    from app.poller import Poller

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="stale-custom@example.test")
    await store.update_account_preferences(
        account["id"], dashboard_preferences={"o2_alert_threshold": 90}
    )
    poller = Poller(store, read_once=None, account_id=account["id"], alert_monitor=AlertMonitor())
    now = datetime(2026, 7, 13, 2, 0, 0, tzinfo=UTC)
    poller._wall_clock = lambda: now.timestamp()
    stale_reading = normalize_reading(
        {
            "heart_rate": 120,
            "oxygen_saturation": 85,
            "battery": 80,
            "last_updated": (now - timedelta(hours=1)).isoformat(),
        },
        "AC123",
    )
    await poller._check_custom_alert(stale_reading)
    notifications = await store.get_notifications(hours=None, account_ids=[account["id"]])
    customs = [n for n in notifications["items"] if n["event_type"] == "custom_low_oxygen"]
    assert customs == []


@pytest.mark.asyncio
async def test_readings_window_filters_by_account_and_device(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    await store.init()
    await auth.init()
    user, session = await make_user(auth, "multi@example.test")
    a1 = await store.create_account(email="one@example.test", user_id=user["id"])
    a2 = await store.create_account(email="two@example.test", user_id=user["id"])
    center = datetime.now(UTC) - timedelta(minutes=10)
    await store.insert_reading(
        OwletReading(device_serial="SOCK1", recorded_at=center, oxygen_saturation=98, heart_rate=130),
        account_id=a1["id"],
    )
    await store.insert_reading(
        OwletReading(device_serial="SOCK2", recorded_at=center, oxygen_saturation=95, heart_rate=125),
        account_id=a2["id"],
    )
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    with client_for(app, session) as client:
        rows = client.get(
            f"/api/readings/window?around={center.strftime('%Y-%m-%dT%H:%M:%SZ')}&span=10&account={a2['id']}&device=SOCK2"
        ).json()
        assert len(rows) == 1
        assert rows[0]["device_serial"] == "SOCK2"


@pytest.mark.asyncio
async def test_charging_reading_excluded_from_summary_insights_and_widget_series(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    await store.init()
    await auth.init()
    user, session = await make_user(auth, "charging@example.test")
    account = await store.create_account(email="sock@example.test", user_id=user["id"])
    now = datetime.now(UTC)

    await store.insert_reading(
        OwletReading(
            device_serial="AC123",
            recorded_at=now - timedelta(minutes=3),
            heart_rate=120,
            oxygen_saturation=98,
            sleep_state="8",
        ),
        account_id=account["id"],
    )
    await store.insert_reading(
        OwletReading(
            device_serial="AC123",
            recorded_at=now - timedelta(minutes=2),
            heart_rate=110,
            oxygen_saturation=80,
            charging=True,
            sleep_state="8",
        ),
        account_id=account["id"],
    )
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    with client_for(app, session) as client:
        summary = client.get("/api/summary?hours=24").json()
        insights = client.get("/api/insights?hours=24").json()
        readings = client.get("/api/readings?hours=24").json()
        series = client.get("/api/widget-series?minutes=10").json()

    assert summary["valid_count"] == 1
    assert summary["offline_count"] == 1
    assert summary["oxygen_saturation"]["avg"] == 98
    assert insights["breathing"]["avg_oxygen_saturation"] == 98
    assert readings[1]["charging"] is True
    assert readings[1]["oxygen_saturation"] == 0
    assert [p["spo2"] for p in series["points"]] == [98]


def test_notifications_ignore_false_string_flags_consistently():
    from app.notifications import extract_notifications

    reading = normalize_reading(
        {
            "sock_off": "off",
            "sock_disconnected": "none",
            "low_oxygen_alert": "null",
            "last_updated": "2026-07-03T10:00:00Z",
        },
        device_serial="AC123",
    )
    assert extract_notifications(reading) == []


@pytest.mark.asyncio
async def test_today_and_tonight_pages_schedule_boot_retry(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    await store.init()
    await auth.init()
    user, session = await make_user(auth, "retry@example.test")
    await store.create_account(email="sock@example.test", user_id=user["id"])
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    with client_for(app, session) as client:
        today = with_page_assets(client, client.get("/").text)
        tonight = with_page_assets(client, client.get("/night").text)
    assert "setTimeout(boot, wait)" in today
    assert "setTimeout(boot, wait)" in tonight


# ---- Phase 1, item 11: UTC at the store boundary ------------------------------


async def _utc_setup(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account_id = await _default_account_id(store)
    auth = AuthStore(store.db_path)
    _, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    return store, account_id, session, app


@pytest.mark.asyncio
async def test_challenge_with_naive_time_does_not_500(tmp_path):
    store, account_id, session, app = await _utc_setup(tmp_path)
    await _seed_reading(store, "2026-07-02T08:00:00Z", spo2=95)
    # A legacy row written before times were normalized: naive, no offset.
    async with aiosqlite.connect(store.db_path) as db:
        await db.execute(
            "INSERT INTO oxygen_challenges (account_id, start_time, end_time, label, notes) "
            "VALUES (?, ?, ?, 'legacy', '')",
            (account_id, "2026-07-02T07:30:00", "2026-07-02T08:30:00"),
        )
        await db.commit()

    with client_for(app, session) as client:
        for path in ("/api/summary", "/api/insights", "/api/rollups"):
            assert client.get(path).status_code == 200, path

    # The next start-up migrates it to UTC, idempotently.
    for _ in range(2):
        reopened = ReadingStore(store.db_path)
        await reopened.init()
        async with aiosqlite.connect(store.db_path) as db:
            row = await (await db.execute("SELECT start_time, end_time FROM oxygen_challenges")).fetchone()
        assert row == ("2026-07-02T07:30:00+00:00", "2026-07-02T08:30:00+00:00")


@pytest.mark.asyncio
async def test_challenge_with_offset_time_selects_correct_readings(tmp_path):
    store, account_id, _, _ = await _utc_setup(tmp_path)
    for minute in (0, 10, 20):                    # 08:00-08:20 UTC
        await _seed_reading(store, f"2026-07-02T08:{minute:02d}:00Z", spo2=95)
    await _seed_reading(store, "2026-07-02T10:10:00Z", spo2=97)   # outside it

    # 10:00-10:30 at +02:00 is 08:00-08:30 UTC.
    async with aiosqlite.connect(store.db_path) as db:
        await db.execute(
            "INSERT INTO oxygen_challenges (account_id, start_time, end_time) VALUES (?, ?, ?)",
            (account_id, "2026-07-02T10:00:00+02:00", "2026-07-02T10:30:00+02:00"),
        )
        await db.commit()

    store = ReadingStore(store.db_path)
    excluded = await store.exclude_challenge_readings(
        await store.get_analysis_readings(hours=None, account_ids=[account_id]),
        account_ids=[account_id],
    )
    assert [r.oxygen_saturation for r in excluded] == [97]


@pytest.mark.asyncio
async def test_window_around_offset_time(tmp_path):
    store, account_id, session, app = await _utc_setup(tmp_path)
    await _seed_reading(store, "2026-07-02T08:00:00Z", spo2=93)
    await _seed_reading(store, "2026-07-02T10:00:00Z", spo2=97)

    with client_for(app, session) as client:
        rows = client.get(
            "/api/readings/window", params={"around": "2026-07-02T10:00:00+02:00", "span": 10}
        ).json()

    assert [r["oxygen_saturation"] for r in rows] == [93]


# Final release P0-4: SS2 row time, offline rows that collide, sleep_state.

def _ss2_payload(o2_at: datetime, move_at: datetime, **extra):
    return {
        "OXYGEN_LEVEL": {"value": 97, "data_updated_at": o2_at.isoformat()},
        "HEART_RATE": {"value": 130, "data_updated_at": o2_at.isoformat()},
        "MOVEMENT": {"value": 3, "data_updated_at": move_at.isoformat()},
        "SLEEP_STATE": {"value": 8, "data_updated_at": move_at.isoformat()},
        **extra,
    }


@pytest.mark.asyncio
async def test_ss2_movement_only_updates_store_one_row(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account_id = await _default_account_id(store)
    o2_at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    for i in range(3):
        r = normalize_reading(_ss2_payload(o2_at, o2_at + timedelta(seconds=5 * (i + 1))), "AC123")
        assert r.recorded_at == o2_at
        await store.insert_reading(r, account_id=account_id)
    rows = await store.get_readings(hours=None, account_ids=[account_id])
    assert len(rows) == 1 and rows[0].recorded_at == o2_at


def test_ss2_sleep_state_is_stored_as_scalar():
    now = datetime.now(UTC)
    assert normalize_reading(_ss2_payload(now, now), "AC123").sleep_state == "8"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_dated", [True, False])
async def test_disconnect_with_unchanged_vitals_time_is_stored_offline(tmp_path, status_dated):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account_id = await _default_account_id(store)
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=2)
    rtv = {"value": '{"ox": 97, "hr": 130}', "data_updated_at": at.isoformat()}
    await store.insert_reading(normalize_reading({"REAL_TIME_VITALS": rtv}, "AC123"), account_id=account_id)
    discon_at = at + timedelta(seconds=20)
    flag = {"value": 1, "data_updated_at": discon_at.isoformat()} if status_dated else {"value": 1}
    offline = normalize_reading({"REAL_TIME_VITALS": rtv, "SOCK_DISCON_ALRT": flag}, "AC123")
    assert offline.recorded_at == at  # same row time as the live reading
    await store.insert_reading(offline, account_id=account_id)

    rows = await store.get_readings(hours=None, account_ids=[account_id])
    assert len(rows) == 2
    assert rows[0].recorded_at == at and rows[0].sock_disconnected is False
    assert rows[1].sock_disconnected is True and rows[1].recorded_at > at
    if status_dated:
        assert rows[1].recorded_at == discon_at

    auth = AuthStore(store.db_path)
    _user, session = await make_user(auth, "owner@example.test")
    app = create_app(store=store, settings=_test_settings(), start_poller=False, auth_store=auth)
    with client_for(app, session) as client:
        assert client.get("/api/widget?hours=24").json()["sock_reporting"] is False


# Final release P0-8: OWLET_EMAIL/OWLET_PASSWORD bind to the matching account.

@pytest.fixture
def env_pollers(monkeypatch):
    import app.main as main_module

    started: list[int] = []

    class FakePoller:
        def __init__(self, account_id):
            self.account_id = account_id
            self.status = "ok"
            self.account_read_failures = 0
            self.interval_seconds = 30
            self.recording_fault = False

        def start(self):
            started.append(self.account_id)

        async def stop(self):
            return None

    class FakeClient:
        async def close(self):
            return None

    async def fake_create(**kwargs):
        return FakePoller(kwargs["account_id"]), FakeClient()

    monkeypatch.setattr(main_module, "create_owlet_poller", fake_create)
    return started


async def _start_with_env_credentials(store, email="env@owlet.test"):
    auth = AuthStore(store.db_path)
    _, session = await make_user(auth, "owner@example.test")
    settings = _test_settings(owlet_email=email, owlet_password="pw")
    app = create_app(store=store, settings=settings, start_poller=True, auth_store=auth)
    with client_for(app, session):
        pass


@pytest.mark.asyncio
async def test_env_credentials_bind_to_the_matching_account_only(tmp_path, env_pollers):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    other = await store.create_account(email="other@owlet.test", display_name="Other baby")
    match = await store.create_account(email="ENV@owlet.test", display_name="Env baby")
    await _start_with_env_credentials(store)
    assert env_pollers == [match["id"]]
    after = await store.get_account(other["id"])
    assert (after["email"], after["display_name"]) == ("other@owlet.test", "Other baby")
    assert len(await store.list_accounts()) == 2


@pytest.mark.asyncio
async def test_env_credentials_create_an_account_when_none_matches(tmp_path, env_pollers):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    other = await store.create_account(email="other@owlet.test", display_name="Other baby")
    await _start_with_env_credentials(store)
    accounts = await store.list_accounts()
    assert len(accounts) == 2
    created = [a for a in accounts if a["id"] != other["id"]][0]
    assert created["email"] == "env@owlet.test"
    assert env_pollers == [created["id"]]
    after = await store.get_account(other["id"])
    assert (after["email"], after["display_name"]) == ("other@owlet.test", "Other baby")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["duplicate", "disconnected"])
async def test_env_credentials_do_not_collect_for_ambiguous_or_disconnected_match(tmp_path, env_pollers, case, caplog):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    first = await store.create_account(email="env@owlet.test")
    if case == "duplicate":
        await store.create_account(email="env@owlet.test")
    else:
        await store.disconnect_account(first["id"])
    await _start_with_env_credentials(store)
    assert env_pollers == []
    assert len(await store.list_accounts()) == (2 if case == "duplicate" else 1)
    assert "OWLET_EMAIL" in caplog.text
