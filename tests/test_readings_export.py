import csv
import io
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.auth_store import AuthStore
from app.main import create_app
from app.store import ReadingStore
from tests.conftest import client_for, make_user
from tests.conftest import test_settings as _test_settings

COLUMNS = [
    "recorded_at", "device_serial", "heart_rate", "oxygen_saturation",
    "movement", "sleep_state", "battery", "skin_temperature",
]


@pytest.fixture
async def export_app(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    await store.init()
    owner, session = await make_user(auth, "owner@example.test")
    other, _ = await make_user(auth, "other@example.test")
    primary = await store.create_account(email="primary@owlet.test", user_id=owner["id"])
    secondary = await store.create_account(email="secondary@owlet.test", user_id=owner["id"])
    foreign = await store.create_account(email="foreign@owlet.test", user_id=other["id"])
    app = create_app(store=store, auth_store=auth, settings=_test_settings(), start_poller=False)
    return store.db_path, app, session, primary["id"], secondary["id"], foreign["id"]


def insert_csv_readings(db_path, rows):
    with sqlite3.connect(db_path) as db:
        db.executemany(
            """
            INSERT INTO readings (
                account_id, device_serial, recorded_at, heart_rate,
                oxygen_saturation, movement, sleep_state, battery, skin_temperature, raw_json
            ) VALUES (?, ?, ?, ?, 98, 0, 'Light, "restful"', 90, NULL, '{}')
            """,
            rows,
        )


def read_csv(response):
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["content-disposition"].startswith('attachment; filename="owlet-readings-')
    assert response.headers["cache-control"] == "no-store"
    rows = csv.reader(io.StringIO(response.text, newline=""))
    assert next(rows) == COLUMNS
    return rows


@pytest.mark.asyncio
async def test_csv_readings_scopes_and_ranges(export_app):
    db_path, app, session, primary, secondary, foreign = export_app
    now = datetime.now(UTC)
    old, week, day = [(now - timedelta(hours=hours)).isoformat() for hours in (200, 30, 1)]
    insert_csv_readings(db_path, [
        (primary, "SOCK,A", old, 110),
        (primary, "SOCK,A", week, 112),
        (primary, "SOCK,A", day, 114),
        (primary, "SOCK-B", day, 120),
        (secondary, "SOCK,A", day, 130),
        (foreign, "SOCK,A", day, 140),
        (foreign, "PRIVATE", day, 150),
    ])
    with client_for(app, session) as client:
        filters = {"account": primary, "device": "SOCK,A"}
        recent = list(read_csv(client.get("/api/readings.csv", params={**filters, "hours": 24})))
        assert recent == [[day, "SOCK,A", "114.0", "98.0", "0.0", 'Light, "restful"', "90.0", ""]]
        last_week = read_csv(client.get("/api/readings.csv", params={**filters, "hours": 168}))
        assert [row[0] for row in last_week] == [week, day]
        all_time = read_csv(client.get("/api/readings.csv", params=filters))
        assert [row[0] for row in all_time] == [old, week, day]
        owned = read_csv(client.get("/api/readings.csv", params={"device": "SOCK,A"}))
        assert [row[2] for row in owned] == ["110.0", "112.0", "114.0", "130.0"]
        assert list(read_csv(client.get("/api/readings.csv", params={"device": "PRIVATE"}))) == []
        assert client.get("/api/readings.csv", params={"account": foreign}).status_code == 404

    assert client_for(app).get("/api/readings.csv").status_code == 401


@pytest.mark.asyncio
async def test_csv_readings_exports_entire_large_range_across_tied_timestamps(export_app):
    db_path, app, session, primary, _, _ = export_app
    start = datetime(2025, 1, 1, tzinfo=UTC)
    count = 150_000
    timestamps = [(start + timedelta(seconds=5 * index)).isoformat() for index in range(count)]
    insert_csv_readings(db_path, ((primary, "SOCK-A", stamp, 110) for stamp in timestamps))
    # The last row of a full batch shares its timestamp with the next batch's first row.
    insert_csv_readings(db_path, [(primary, "SOCK-B", timestamps[1999], 120)])

    with client_for(app, session) as client:
        response = client.get("/api/readings.csv", params={"account": primary})
        rows = read_csv(response)
        for index, stamp in enumerate(timestamps):
            assert next(rows)[:3] == [stamp, "SOCK-A", "110.0"]
            if index == 1999:
                assert next(rows)[:3] == [stamp, "SOCK-B", "120.0"]
        assert next(rows, None) is None
