import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.models import OwletReading, normalize_reading
from app.store import ReadingStore
from app.timeutil import parse_time


@pytest.mark.parametrize("value", ["2026-12-01T03:00:00", "2026-11-30T22:00:00-05:00"])
def test_parse_time_normalizes_to_utc(value):
    parsed = parse_time(value)
    assert parsed == datetime(2026, 12, 1, 3, tzinfo=UTC)
    assert parsed.tzinfo is UTC


@pytest.mark.asyncio
async def test_empty_account_scope_excludes_all_challenge_readings(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    reading = normalize_reading(
        {"heart_rate": 120, "oxygen_saturation": 98, "last_updated": "2026-07-02T01:00:00Z"},
        "PRIVATE",
    )
    assert await store.exclude_challenge_readings([reading], account_ids=[]) == []


def test_normalize_reading_accepts_common_pyowlet_property_names():
    raw = {
        "heart_rate": 128,
        "oxygen_saturation": 97,
        "battery": 84,
        "movement": 12,
        "sleep_state": "LIGHT_SLEEP",
        "skin_temperature": 36.4,
        "last_updated": "2026-07-02T03:04:05Z",
    }

    reading = normalize_reading(raw, device_serial="AC123")

    assert reading.device_serial == "AC123"
    assert reading.heart_rate == 128
    assert reading.oxygen_saturation == 97
    assert reading.battery == 84
    assert reading.movement == 12
    assert reading.sleep_state == "LIGHT_SLEEP"
    assert reading.skin_temperature == 36.4
    assert reading.recorded_at.isoformat().startswith("2026-07-02T03:04:05")


def test_normalize_reading_accepts_legacy_ayla_property_names():
    raw = {
        "HEART_RATE": 121,
        "OXYGEN_LEVEL": 96,
        "BATT_LEVEL": 77,
        "MOVEMENT": 3,
        "SLEEP_STATE": 2,
        "SKIN_TEMPERATURE": 36.1,
        "timestamp": 1782951845,
    }

    reading = normalize_reading(raw, device_serial="AC999")

    assert reading.heart_rate == 121
    assert reading.oxygen_saturation == 96
    assert reading.battery == 77
    assert reading.movement == 3
    assert reading.sleep_state == "2"
    assert reading.skin_temperature == 36.1


@pytest.mark.asyncio
async def test_store_inserts_and_queries_recent_readings(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    account = await store.create_account(email="seed@example.test")

    first = normalize_reading(
        {"heart_rate": 120, "oxygen_saturation": 98, "last_updated": "2026-07-02T01:00:00Z"},
        device_serial="AC123",
    )
    second = normalize_reading(
        {"heart_rate": 130, "oxygen_saturation": 96, "last_updated": "2026-07-02T02:00:00Z"},
        device_serial="AC123",
    )

    await store.insert_reading(first, account_id=account["id"])
    await store.insert_reading(second, account_id=account["id"])
    rows = await store.get_readings(hours=24)

    assert [row.heart_rate for row in rows] == [120, 130]
    assert [row.oxygen_saturation for row in rows] == [98, 96]

    summary = await store.get_summary(hours=24)
    assert summary["count"] == 2
    assert summary["heart_rate"]["avg"] == 125
    assert summary["heart_rate"]["trend"] == "up"
    assert summary["oxygen_saturation"]["trend"] == "down"


@pytest.mark.asyncio
async def test_prepared_history_anchors_and_limits_within_scope(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    account = (await store.create_account(email="owner@example.test"))["id"]
    other = (await store.create_account(email="other@example.test"))["id"]
    for account_id, serial, timestamp, spo2 in [
        (account, "AC123", "2025-01-01T00:15:00Z", 91),
        (account, "AC123", "2025-01-01T00:30:00Z", 92),
        (account, "AC123", "2025-01-01T01:00:00Z", 93),
        (account, "AC123", "2025-01-01T01:30:00Z", 94),
        (account, "B200", "2025-01-01T12:00:00Z", 95),
        (other, "AC123", "2025-01-01T13:00:00Z", 96),
    ]:
        await store.insert_reading(
            OwletReading(device_serial=serial, recorded_at=timestamp, heart_rate=120, oxygen_saturation=spo2),
            account_id=account_id,
        )

    scoped = await store.prepare_history(hours=1, device_serial="AC123", account_ids=[account])
    assert [row.oxygen_saturation for row in scoped.readings] == [92, 93, 94]

    limited = await store.prepare_history(hours=1, device_serial="AC123", account_ids=[account], limit=2)
    assert [row.oxygen_saturation for row in limited.readings] == [93, 94]
    assert [row.oxygen_saturation for row in limited.statistics_readings] == [93, 94]

    unrestricted = await store.prepare_history(hours=1, device_serial="AC123", account_ids=None)
    assert [row.oxygen_saturation for row in unrestricted.readings] == [96]

    empty = await store.prepare_history(hours=1, device_serial="AC123", account_ids=[])
    assert empty.readings == empty.statistics_readings == []


@pytest.mark.asyncio
async def test_store_can_return_all_readings_or_recent_window(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    account = await store.create_account(email="seed@example.test")

    for timestamp, hr in [
        ("2026-06-30T02:00:00Z", 110),
        ("2026-07-02T01:00:00Z", 120),
        ("2026-07-02T02:00:00Z", 130),
    ]:
        await store.insert_reading(
            normalize_reading(
                {"heart_rate": hr, "oxygen_saturation": 97, "last_updated": timestamp},
                device_serial="AC123",
            ),
            account_id=account["id"],
        )

    all_rows = await store.get_readings(hours=None)
    recent_rows = await store.get_readings(hours=24)
    summary = await store.get_summary(hours=None)

    assert [row.heart_rate for row in all_rows] == [110, 120, 130]
    assert [row.heart_rate for row in recent_rows] == [120, 130]
    assert summary["count"] == 3
    assert summary["window"] == "all"
    assert summary["first_recorded_at"].startswith("2026-06-30")
    assert summary["last_recorded_at"].startswith("2026-07-02")


@pytest.mark.asyncio
async def test_store_migrates_legacy_rows_to_default_account(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_serial TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                heart_rate REAL,
                oxygen_saturation REAL,
                battery REAL,
                movement REAL,
                sleep_state TEXT,
                skin_temperature REAL,
                raw_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(device_serial, recorded_at)
            );
            CREATE TABLE notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_serial TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                heart_rate REAL,
                oxygen_saturation REAL,
                battery REAL,
                sleep_state TEXT,
                details_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(device_serial, recorded_at, event_type)
            );
            CREATE TABLE oxygen_challenges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                start_time TEXT NOT NULL,
                end_time TEXT,
                label TEXT NOT NULL DEFAULT 'Oxygen challenge',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO readings (device_serial, recorded_at, heart_rate, oxygen_saturation, battery, movement, sleep_state, skin_temperature, raw_json)
            VALUES ('AC123', '2026-07-02T01:00:00+00:00', 120, 98, 100, 0, '1', 32, '{"heart_rate": 120}');
            INSERT INTO notifications (device_serial, recorded_at, event_type, severity, title, message, heart_rate, oxygen_saturation, battery, sleep_state, details_json)
            VALUES ('AC123', '2026-07-02T01:00:00+00:00', 'low_battery', 'warning', 'Low battery', 'Battery low', 120, 98, 10, '1', '{}');
            INSERT INTO metadata (key, value) VALUES ('notifications_schema_version', '5');
            INSERT INTO oxygen_challenges (start_time, end_time, label, notes)
            VALUES ('2026-07-02T00:00:00+00:00', '2026-07-02T00:30:00+00:00', 'Legacy challenge', 'kept');
            """
        )

    store = ReadingStore(db_path)
    await store.init()

    accounts = await store.list_accounts()
    assert len(accounts) == 1
    assert accounts[0]["display_name"] == "Default account"
    default_account_id = accounts[0]["id"]

    with sqlite3.connect(db_path) as db:
        reading_account_ids = [row[0] for row in db.execute("SELECT DISTINCT account_id FROM readings")]
        notification_account_ids = [row[0] for row in db.execute("SELECT DISTINCT account_id FROM notifications")]
        challenge_account_ids = [row[0] for row in db.execute("SELECT DISTINCT account_id FROM oxygen_challenges")]
        reading_indexes = [row[1] for row in db.execute("PRAGMA index_list(readings)")]
        notification_indexes = [row[1] for row in db.execute("PRAGMA index_list(notifications)")]

    assert reading_account_ids == [default_account_id]
    assert notification_account_ids == [default_account_id]
    assert challenge_account_ids == [default_account_id]
    assert "idx_readings_account_device_time_unique" in reading_indexes
    assert "idx_notifications_account_device_event_unique" in notification_indexes


@pytest.mark.asyncio
async def test_store_namespaces_readings_by_account(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    first_account = await store.create_account(email="first@example.com", region="world")
    second_account = await store.create_account(email="second@example.com", region="world")
    reading = normalize_reading(
        {"heart_rate": 120, "oxygen_saturation": 98, "last_updated": "2026-07-02T01:00:00Z"},
        device_serial="AC123",
    )
    other_reading = normalize_reading(
        {"heart_rate": 130, "oxygen_saturation": 96, "last_updated": "2026-07-02T01:00:00Z"},
        device_serial="AC123",
    )

    await store.insert_reading(reading, account_id=first_account["id"])
    await store.insert_reading(other_reading, account_id=second_account["id"])

    first_rows = await store.get_readings(hours=None, account_id=first_account["id"])
    second_rows = await store.get_readings(hours=None, account_id=second_account["id"])
    all_devices = await store.list_devices()
    first_devices = await store.list_devices(account_id=first_account["id"])

    assert [row.heart_rate for row in first_rows] == [120]
    assert [row.heart_rate for row in second_rows] == [130]
    assert len(all_devices) == 2
    assert all_devices[0]["account_id"] in {first_account["id"], second_account["id"]}
    assert len(first_devices) == 1
    assert first_devices[0]["account_id"] == first_account["id"]


@pytest.mark.asyncio
async def test_store_persists_account_tokens_without_password(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(
        email="token@example.com",
        region="world",
        api_token="api-one",
        api_token_expiry=1783000000.0,
        refresh_token="refresh-one",
    )

    await store.update_account_tokens(
        account["id"],
        api_token="api-two",
        api_token_expiry=1784000000.0,
        refresh_token="refresh-two",
        status="active",
    )
    accounts = await store.list_accounts()

    saved = next(item for item in accounts if item["id"] == account["id"])
    assert saved["email"] == "token@example.com"
    assert saved["api_token"] == "api-two"
    assert saved["api_token_expiry"] == 1784000000.0
    assert saved["refresh_token"] == "refresh-two"
    assert saved["status"] == "active"

    updated = await store.update_account_preferences(
        account["id"],
        display_name="Night profile",
        dashboard_preferences={
            "chart_visibility": {"heartRate": False},
            "chart_settings": {"window": "72", "challenge_bands": False},
        },
    )
    updated = await store.update_account_preferences(
        account["id"],
        dashboard_preferences={"chart_visibility": {"oxygen": True}},
    )
    assert updated["display_name"] == "Night profile"
    assert updated["dashboard_preferences"]["chart_visibility"] == {"heartRate": False, "oxygen": True}
    assert updated["dashboard_preferences"]["chart_settings"]["window"] == "72"
    assert updated["dashboard_preferences"]["chart_settings"]["challenge_bands"] is False


@pytest.mark.asyncio
async def test_account_ids_scope_readings_and_devices(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    a = await store.create_account(email="a@x.y", user_id=1)
    b = await store.create_account(email="b@x.y", user_id=2)
    for account, hr in ((a, 100), (b, 150)):
        await store.insert_reading(
            normalize_reading(
                {"heart_rate": hr, "oxygen_saturation": 95, "last_updated": "2026-07-02T01:00:00Z"},
                f"S{account['id']}",
            ),
            account_id=account["id"],
        )
    only_a = await store.get_readings(hours=None, account_ids=[a["id"]])
    both = await store.get_readings(hours=None, account_ids=[a["id"], b["id"]])
    none = await store.get_readings(hours=None, account_ids=[])
    assert [r.heart_rate for r in only_a] == [100]
    assert len(both) == 2
    assert none == []
    assert [d["account_id"] for d in await store.list_devices(account_ids=[b["id"]])] == [b["id"]]
    assert (await store.get_summary(hours=None, account_ids=[a["id"]]))["count"] == 1
    assert (await store.get_notifications(account_ids=[]))["items"] == []


@pytest.mark.asyncio
async def test_list_accounts_filters_by_user_and_get_account_enforces_owner(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    mine = await store.create_account(email="mine@x.y", user_id=7)
    await store.create_account(email="theirs@x.y", user_id=8)
    assert [a["id"] for a in await store.list_accounts(user_id=7)] == [mine["id"]]
    assert (await store.get_account(mine["id"], user_id=7))["id"] == mine["id"]
    with pytest.raises(KeyError):
        await store.get_account(mine["id"], user_id=8)


@pytest.mark.asyncio
async def test_fresh_db_creates_no_default_account(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    assert await store.list_accounts() == []


@pytest.fixture
async def legacy_open_challenge(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    account = await store.create_account(email="a@example.test", user_id=1)
    other = await store.create_account(email="b@example.test", user_id=2)
    start = datetime(2026, 7, 2, tzinfo=UTC)
    for owner, reading_time in ((account, start), (other, start + timedelta(hours=1))):
        await store.insert_reading(
            OwletReading(device_serial="AC1", recorded_at=reading_time, oxygen_saturation=89),
            account_id=owner["id"],
        )
    with sqlite3.connect(store.db_path) as db:
        db.execute(
            "INSERT INTO oxygen_challenges (account_id, start_time, label, notes) VALUES (?, ?, ?, ?)",
            (account["id"], (start - timedelta(hours=1)).isoformat(), "Legacy", "Keep these notes"),
        )
    return store.db_path, account["id"], start


@pytest.mark.asyncio
async def test_open_challenge_closes_at_its_accounts_latest_reading(legacy_open_challenge, caplog):
    db_path, account_id, latest = legacy_open_challenge
    upgraded = ReadingStore(db_path)
    with caplog.at_level("INFO", logger="app.store"):
        await upgraded.init()

    with sqlite3.connect(db_path) as db:
        row = db.execute("SELECT account_id, end_time, label, notes FROM oxygen_challenges").fetchone()
    assert row == (account_id, latest.isoformat(), "Legacy", "Keep these notes")
    assert "Closed 1 open oxygen challenges" in caplog.messages
    assert (await upgraded.get_summary(hours=None, account_id=account_id))["challenge_count"] == 1


@pytest.mark.asyncio
async def test_reading_after_upgrade_is_included_after_restart(legacy_open_challenge):
    db_path, account_id, latest = legacy_open_challenge
    upgraded = ReadingStore(db_path)
    await upgraded.init()
    await upgraded.insert_reading(
        OwletReading(device_serial="AC1", recorded_at=latest + timedelta(minutes=1), oxygen_saturation=98),
        account_id=account_id,
    )

    restarted = ReadingStore(db_path)
    summary = await restarted.get_summary(hours=None, account_id=account_id)
    assert summary["challenge_count"] == 1
    assert summary["oxygen_saturation"]["avg"] == 98
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT end_time FROM oxygen_challenges").fetchone() == (latest.isoformat(),)


@pytest.mark.asyncio
async def test_restored_open_challenge_with_no_readings_closes_at_upgrade(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    account_id = (await store.create_account(email="a@example.test", user_id=1))["id"]
    start = datetime.now(UTC) - timedelta(hours=1)
    # A restored open row is migrated on the next startup, even on an already initialized database.
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO oxygen_challenges (account_id, start_time) VALUES (?, ?)",
            (account_id, start.isoformat()),
        )

    before = datetime.now(UTC)
    restarted = ReadingStore(db_path)
    await restarted.init()
    [(saved_start, saved_end)] = await restarted.get_oxygen_challenge_intervals(account_id=account_id)
    assert saved_start == start
    assert before <= saved_end <= datetime.now(UTC)
    await restarted.insert_reading(
        OwletReading(device_serial="AC1", recorded_at=saved_end + timedelta(minutes=1), oxygen_saturation=97),
        account_id=account_id,
    )
    summary = await ReadingStore(db_path).get_summary(hours=None, account_id=account_id)
    assert summary["challenge_count"] == 0
    assert summary["oxygen_saturation"]["avg"] == 97


# --- frozen vitals while the base station is off ---------------------------

def _base_off_reading(seconds: int, hr: float = 159, spo2: float = 96, base_on: int = 0, mv: int = 50):
    """Shape of the real payload: fresh packets (movement changes) but HR/SpO2
    pinned, no Owlet timestamp, base_station_on reported separately."""
    from datetime import UTC, datetime, timedelta

    raw = {
        "base_station_on": base_on,
        "sock_off": False,
        "sock_disconnected": False,
        "REAL_TIME_VITALS": {"value": f'{{"ox":{spo2},"hr":{hr},"mv":{mv},"bso":{base_on},"srf":3}}'},
    }
    reading = normalize_reading(raw, device_serial="AC123")
    reading.recorded_at = datetime(2026, 11, 12, 13, 46, tzinfo=UTC) + timedelta(seconds=seconds)
    return reading


def test_frozen_vitals_with_base_off_are_flagged_offline():
    from app.quality import FrozenVitalsDetector, is_offline_reading

    detector = FrozenVitalsDetector()
    marked = [detector.mark(_base_off_reading(s, mv=s % 97)) for s in range(0, 600, 10)]
    # The first 90 s look like any other reading; after that they are frozen.
    assert not any(r.vitals_frozen for r in marked[:9])
    assert all(r.vitals_frozen and is_offline_reading(r) for r in marked[9:])
    assert marked[-1].raw["vitals_frozen"] is True


def test_changing_vitals_with_base_off_stay_live():
    from app.quality import FrozenVitalsDetector

    detector = FrozenVitalsDetector()
    marked = [detector.mark(_base_off_reading(s, hr=150 + (s // 30) % 5)) for s in range(0, 600, 10)]
    assert not any(r.vitals_frozen for r in marked)


def test_steady_vitals_with_base_on_are_not_flagged():
    from app.quality import FrozenVitalsDetector

    detector = FrozenVitalsDetector()
    marked = [detector.mark(_base_off_reading(s, base_on=1)) for s in range(0, 600, 10)]
    assert not any(r.vitals_frozen for r in marked)


@pytest.mark.asyncio
async def test_frozen_flag_survives_storage(tmp_path):
    from app.quality import FrozenVitalsDetector, is_offline_reading

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="frozen@example.test")
    detector = FrozenVitalsDetector()
    for s in range(0, 200, 10):
        await store.insert_reading(detector.mark(_base_off_reading(s)), account_id=account["id"])

    latest = await store.get_latest_device_reading(account_id=account["id"], device_serial="AC123")
    assert latest is not None and latest.vitals_frozen and is_offline_reading(latest)
    listed = await store.get_readings(hours=None, account_ids=[account["id"]])
    assert listed[-1].vitals_frozen and not listed[0].vitals_frozen
    analysis = await store.get_analysis_readings(hours=None, account_ids=[account["id"]])
    assert analysis[-1].vitals_frozen and not analysis[0].vitals_frozen


@pytest.mark.asyncio
async def test_startup_backfills_frozen_vitals_once(tmp_path):
    from app.quality import is_offline_reading

    path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(path)
    await store.init()
    account = await store.create_account(email="old@example.test")
    # Rows written before the detector existed: frozen but unflagged.
    for s in range(0, 300, 10):
        await store.insert_reading(_base_off_reading(s), account_id=account["id"])
    # A real, changing base-off stretch on another device stays live.
    for s in range(0, 300, 10):
        r = _base_off_reading(s, hr=150 + (s // 30) % 5)
        r.device_serial = "AC999"
        await store.insert_reading(r, account_id=account["id"])
    with sqlite3.connect(path) as db:
        # Pass 1 already ran: an older build then wrote these rows unflagged.
        db.execute("UPDATE metadata SET value = '1' WHERE key = 'frozen_vitals_backfill'")

    reopened = ReadingStore(path)
    await reopened.init()
    rows = await reopened.get_readings(hours=None, account_ids=[account["id"]])
    frozen = [r for r in rows if r.device_serial == "AC123"]
    live = [r for r in rows if r.device_serial == "AC999"]
    assert not any(r.vitals_frozen for r in frozen[:9])
    assert all(r.vitals_frozen and is_offline_reading(r) for r in frozen[9:])
    assert not any(r.vitals_frozen for r in live)
    with sqlite3.connect(path) as db:
        marker = db.execute("SELECT value FROM metadata WHERE key = 'frozen_vitals_backfill'").fetchone()
    assert marker == ("2",)


@pytest.mark.asyncio
async def test_init_can_defer_backfills_until_serving(tmp_path):
    path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(path)
    await store.init()
    account = await store.create_account(email="old@example.test")
    for s in range(0, 300, 10):
        await store.insert_reading(_base_off_reading(s), account_id=account["id"])
    with sqlite3.connect(path) as db:
        db.execute("UPDATE metadata SET value = '1' WHERE key = 'frozen_vitals_backfill'")

    deferred = ReadingStore(path)
    await deferred.init(run_backfills=False)
    with sqlite3.connect(path) as db:
        before = db.execute("SELECT value FROM metadata WHERE key = 'frozen_vitals_backfill'").fetchone()
    assert before == ("1",)

    await deferred.run_deferred_backfills()
    with sqlite3.connect(path) as db:
        after = db.execute("SELECT value FROM metadata WHERE key = 'frozen_vitals_backfill'").fetchone()
    assert after == ("2",)


@pytest.mark.asyncio
async def test_owlet_password_encrypted_with_dpapi_on_windows_and_legacy_plaintext_readable(tmp_path):
    import sys

    path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(path)
    await store.init()
    account = await store.create_account(email="dpapi@example.test", owlet_password="my-secret-pw")
    assert account["owlet_password"] == "my-secret-pw"

    with sqlite3.connect(path) as db:
        raw_val = db.execute(
            "SELECT owlet_password FROM accounts WHERE id = ?", (account["id"],)
        ).fetchone()[0]
    if sys.platform == "win32":
        assert raw_val.startswith("dpapi:")
        assert "my-secret-pw" not in raw_val

    await store.update_account_login(account["id"], region="world", owlet_password="updated-pw")
    assert (await store.get_account(account["id"]))["owlet_password"] == "updated-pw"
    if sys.platform == "win32":
        with sqlite3.connect(path) as db:
            raw_updated = db.execute(
                "SELECT owlet_password FROM accounts WHERE id = ?", (account["id"],)
            ).fetchone()[0]
        assert raw_updated.startswith("dpapi:")
        assert "updated-pw" not in raw_updated

    # Legacy unencrypted desktop rows remain readable transparently.
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE accounts SET owlet_password = ? WHERE id = ?",
            ("legacy-plain", account["id"]),
        )
    assert (await store.get_account(account["id"]))["owlet_password"] == "legacy-plain"


@pytest.mark.asyncio
async def test_future_dated_row_does_not_hide_live_readings_and_offsets_normalize_to_utc(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="tz@example.test")
    now = datetime.now(UTC)
    live_local = normalize_reading(
        {
            "oxygen_saturation": 98,
            "heart_rate": 130,
            "last_updated": (now - timedelta(minutes=5)).astimezone(
                datetime.now().astimezone().tzinfo
            ).isoformat(),
        },
        "AC1",
    )
    assert live_local.recorded_at.tzinfo == UTC
    await store.insert_reading(live_local, account_id=account["id"])
    # Rogue far-future row must not displace live readings from the 1h window.
    await store.insert_reading(
        OwletReading(
            device_serial="AC1",
            recorded_at=now + timedelta(days=5),
            oxygen_saturation=80,
            heart_rate=120,
        ),
        account_id=account["id"],
    )
    recent = await store.get_readings(hours=1, account_ids=[account["id"]])
    assert [r.oxygen_saturation for r in recent] == [98]
    analysis = await store.get_analysis_readings(hours=1, account_ids=[account["id"]])
    assert [r.oxygen_saturation for r in analysis] == [98]


@pytest.mark.asyncio
async def test_offline_or_charging_status_update_does_not_overwrite_captured_live_vitals(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="protect@example.test")
    ts = "2026-07-02T01:00:00Z"

    live = normalize_reading(
        {"heart_rate": 125, "oxygen_saturation": 97, "sleep_state": 8, "last_updated": ts},
        device_serial="AC1",
    )
    await store.insert_reading(live, account_id=account["id"])

    charging_dup = normalize_reading(
        {"heart_rate": 0, "oxygen_saturation": 0, "charging": 1, "last_updated": ts},
        device_serial="AC1",
    )
    sock_off_dup = normalize_reading(
        {"heart_rate": 125, "oxygen_saturation": 97, "last_updated": ts,
         "SOCK_OFF": {"value": 1, "data_updated_at": "2026-07-02T01:00:30Z"}},
        device_serial="AC1",
    )
    await store.insert_reading(charging_dup, account_id=account["id"])
    await store.insert_reading(sock_off_dup, account_id=account["id"])

    rows = await store.get_readings(hours=None, account_ids=[account["id"]])
    # The live row is kept; each transition is stored at its own later time
    # instead of being dropped (final release P0-4).
    assert len(rows) == 3
    assert rows[0].heart_rate == 125
    assert rows[0].oxygen_saturation == 97
    assert rows[0].charging is False
    assert rows[0].sock_off is False
    # sock-off is dated by its SOCK_OFF property; charging by receipt time.
    assert rows[1].sock_off is True and rows[1].recorded_at.isoformat().startswith("2026-07-02T01:00:30")
    assert rows[2].charging is True and rows[2].recorded_at > rows[1].recorded_at

    notifications = await store.get_notifications(hours=None, account_ids=[account["id"]])
    assert any(n["event_type"] == "sock_off" for n in notifications["items"])


@pytest.mark.asyncio
async def test_raw_only_disconnect_and_sock_off_flags_survive_slim_raw_and_storage(tmp_path):
    from app.quality import is_offline_reading

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="flags@example.test")

    r_discon = normalize_reading(
        {
            "heart_rate": 120,
            "oxygen_saturation": 97,
            "SOCK_DISCON_ALRT": {"value": 1},
            "last_updated": "2026-07-02T01:00:00Z",
        },
        device_serial="AC1",
    )
    r_off = normalize_reading(
        {
            "heart_rate": 120,
            "oxygen_saturation": 97,
            "SOCK_OFF": {"value": 1},
            "last_updated": "2026-07-02T01:05:00Z",
        },
        device_serial="AC1",
    )
    await store.insert_reading(r_discon, account_id=account["id"])
    await store.insert_reading(r_off, account_id=account["id"])

    rows = await store.get_readings(hours=None, account_ids=[account["id"]])
    analysis = await store.get_analysis_readings(hours=None, account_ids=[account["id"]])
    assert rows[0].sock_disconnected is True and is_offline_reading(rows[0])
    assert rows[1].sock_off is True and is_offline_reading(rows[1])
    assert analysis[0].sock_disconnected is True and is_offline_reading(analysis[0])
    assert analysis[1].sock_off is True and is_offline_reading(analysis[1])


@pytest.mark.asyncio
async def test_get_spo2_series_excludes_charging_offline_and_frozen_rows(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="series@example.test")
    now = datetime.now(UTC)

    await store.insert_reading(
        OwletReading(
            device_serial="AC1",
            recorded_at=now - timedelta(minutes=6),
            heart_rate=130,
            oxygen_saturation=98,
        ),
        account_id=account["id"],
    )
    await store.insert_reading(
        OwletReading(
            device_serial="AC1",
            recorded_at=now - timedelta(minutes=5),
            heart_rate=130,
            oxygen_saturation=95,
            charging=True,
        ),
        account_id=account["id"],
    )
    await store.insert_reading(
        OwletReading(
            device_serial="AC1",
            recorded_at=now - timedelta(minutes=4),
            heart_rate=130,
            oxygen_saturation=94,
            sock_off=True,
        ),
        account_id=account["id"],
    )
    await store.insert_reading(
        OwletReading(
            device_serial="AC1",
            recorded_at=now - timedelta(minutes=3),
            heart_rate=130,
            oxygen_saturation=93,
            sock_disconnected=True,
        ),
        account_id=account["id"],
    )
    await store.insert_reading(
        OwletReading(
            device_serial="AC1",
            recorded_at=now - timedelta(minutes=2),
            heart_rate=130,
            oxygen_saturation=92,
            vitals_frozen=True,
        ),
        account_id=account["id"],
    )
    await store.insert_reading(
        OwletReading(
            device_serial="AC1",
            recorded_at=now - timedelta(minutes=1),
            heart_rate=132,
            oxygen_saturation=97,
        ),
        account_id=account["id"],
    )

    series = await store.get_spo2_series(
        account_id=account["id"],
        device_serial="AC1",
        since=now - timedelta(minutes=10),
    )
    assert [spo2 for _, spo2 in series] == [98.0, 97.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_delete", [False, True], ids=["complete", "rollback"])
async def test_delete_account_removes_all_children_atomically(tmp_path, fail_delete):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    account = await store.create_account(email="delete@example.test", user_id=1)
    other = await store.create_account(email="keep@example.test", user_id=2)
    child_values = {
        "readings": {"device_serial": "S1", "recorded_at": "2026-12-01T00:00:00Z", "raw_json": "{}"},
        "notifications": {
            "device_serial": "S1", "recorded_at": "2026-12-01T00:00:00Z",
            "event_type": "test", "severity": "info", "title": "Test", "message": "Test",
            "details_json": "{}",
        },
        "oxygen_challenges": {"start_time": "2026-12-01T00:00:00Z"},
        "care_events": {"at": "2026-12-01T00:00:00Z", "kind": "note"},
        "device_snapshots": {"device_serial": "S1", "signature": "test", "payload_json": "{}"},
    }
    with sqlite3.connect(store.db_path) as db:
        for owner in (account, other):
            for table, values in child_values.items():
                row = {"account_id": owner["id"], **values}
                db.execute(
                    f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                    tuple(row.values()),
                )
        if fail_delete:
            # Fail after readings and notifications were deleted in the transaction.
            db.execute("""
                CREATE TRIGGER reject_challenge_delete BEFORE DELETE ON oxygen_challenges
                BEGIN SELECT RAISE(ABORT, 'simulated deletion failure'); END
            """)

    assert await store.delete_account(account["id"], user_id=other["user_id"]) == 0
    if fail_delete:
        with pytest.raises(sqlite3.IntegrityError, match="simulated deletion failure"):
            await store.delete_account(account["id"], user_id=account["user_id"])
    else:
        assert await store.delete_account(account["id"], user_id=account["user_id"]) == 1

    with sqlite3.connect(store.db_path) as db:
        for table in ("accounts", *child_values):
            column = "id" if table == "accounts" else "account_id"
            for owner, expected in ((account, int(fail_delete)), (other, 1)):
                count = db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (owner["id"],)
                ).fetchone()[0]
                assert count == expected, (table, owner["id"])
