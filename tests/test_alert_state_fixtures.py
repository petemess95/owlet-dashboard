"""Generate the checked-in Rust alert-state fixtures through the real route.

Set UPDATE_ALERT_STATE_FIXTURES=1 and run this test to refresh them.
"""

import json
import os
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.alerts import AlertMonitor
from app.models import OwletReading
from tests.conftest import client_for, make_user

FIXTURES = Path(__file__).parent / "fixtures" / "alert_state" / "payloads.json"
START = datetime(2025, 1, 1, tzinfo=UTC)


async def test_shared_alert_state_fixtures(app_bundle, monkeypatch):
    app, store, auth = app_bundle
    await store.init()
    user, session = await make_user(auth, "fixture@example.test")
    account = await store.create_account(email="sock@example.test", user_id=user["id"])
    account_id = account["id"]
    monitor = AlertMonitor()
    now = START.timestamp()
    monkeypatch.setattr("app.main.ALERTS", monitor)
    monkeypatch.setattr("app.main.monotonic_now", lambda: now)

    def observe(spo2):
        monitor.observe(
            account_id,
            "Baby",
            OwletReading(
                device_serial="A1", oxygen_saturation=spo2, heart_rate=120,
                recorded_at=START + timedelta(seconds=now - START.timestamp()),
            ),
            90, 86, now, wall_now=now,
        )

    with client_for(app, session) as client:
        def snapshot():
            response = client.get("/api/alert-state")
            assert response.status_code == 200
            return response.json()

        idle = snapshot()
        collector = SimpleNamespace(
            account_id=account_id, _task=None, status="starting",
            recording_fault=False, interval_seconds=5, stop=AsyncMock(),
        )
        app.state.owlet_state["pollers"] = [collector]
        starting = snapshot()
        collector.status = "ok"
        observe(97)
        fresh = snapshot()
        now += 1
        observe(None)
        sock_off = snapshot()
        for _ in range(3):
            now += 1
            observe(80)
        red = snapshot()

    # Only compatibility variants are edited. Current producer snapshots above
    # pass through AlertMonitor.state and the route's real collector enrichment.
    missing = deepcopy(fresh)
    mistyped = deepcopy(fresh)
    for key in ("collecting", "recording_fault", "poll_interval_seconds", "snooze_seconds"):
        del missing[key]
        mistyped[key] = "invalid"
    for key in ("stale", "sock_reporting", "charging"):
        del missing["devices"][0][key]
        mistyped["devices"][0][key] = "false"
    unknown = deepcopy(fresh)
    unknown["future_server_field"] = {"example": True}
    unknown["devices"][0]["future_device_field"] = [1, 2]
    malformed_devices = {**fresh, "devices": {"stale": False}}
    malformed_device_entries = {**fresh, "devices": [None, [], 7, *fresh["devices"]]}
    malformed_red = deepcopy(red)
    malformed_red["recording_fault"] = {"invalid": True}
    malformed_red["devices"][0]["charging"] = "false"

    payloads = {
        "idle": idle,
        "starting": starting,
        "fresh": fresh,
        "sock_off": sock_off,
        "red": red,
        "missing": missing,
        "mistyped": mistyped,
        "unknown": unknown,
        "malformed_devices": malformed_devices,
        "malformed_device_entries": malformed_device_entries,
        "malformed_red": malformed_red,
    }
    if os.environ.get("UPDATE_ALERT_STATE_FIXTURES") == "1":
        FIXTURES.parent.mkdir(parents=True, exist_ok=True)
        FIXTURES.write_text(json.dumps(payloads, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert json.loads(FIXTURES.read_text(encoding="utf-8")) == payloads
