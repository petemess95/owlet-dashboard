import pytest

from app.auth_store import AuthStore
from app.main import create_app
from app.models import normalize_reading
from app.store import ReadingStore
from tests.conftest import client_for, make_user
from tests.conftest import test_settings as _settings_for


@pytest.fixture
async def two_tenants(tmp_path):
    db_path = tmp_path / "owlet.sqlite3"
    store = ReadingStore(db_path)
    await store.init()
    auth = AuthStore(db_path)
    alice, alice_session = await make_user(auth, "alice@example.test")
    bob, _bob_session = await make_user(auth, "bob@example.test")
    alice_acc = await store.create_account(email="alice-sock@x.y", user_id=alice["id"])
    bob_acc = await store.create_account(email="bob-sock@x.y", user_id=bob["id"])
    for acc, hr in ((alice_acc, 110), (bob_acc, 155)):
        await store.insert_reading(
            normalize_reading(
                {"heart_rate": hr, "oxygen_saturation": 95, "last_updated": "2026-07-02T01:00:00Z"},
                f"SOCK{acc['id']}",
            ),
            account_id=acc["id"],
        )
    challenge = await store.create_oxygen_challenge(
        "2026-07-02T00:00:00Z", end_time="2026-07-02T00:30:00Z", account_id=bob_acc["id"]
    )
    app = create_app(store=store, settings=_settings_for(), start_poller=False, auth_store=auth)
    return app, alice_session, alice_acc, bob_acc, challenge


@pytest.mark.asyncio
async def test_data_endpoints_scoped_to_session_user(two_tenants):
    app, alice_session, alice_acc, bob_acc, _challenge = two_tenants
    with client_for(app, alice_session) as client:
        assert [a["id"] for a in client.get("/api/accounts").json()["accounts"]] == [alice_acc["id"]]
        assert {r["heart_rate"] for r in client.get("/api/readings").json()} == {110}
        assert {d["account_id"] for d in client.get("/api/devices").json()["devices"]} == {alice_acc["id"]}
        assert client.get("/api/summary").json()["count"] == 1
        for path in ("readings", "devices", "summary", "insights", "rollups",
                     "notifications", "oxygen-challenges", "widget"):
            assert client.get(f"/api/{path}?account={bob_acc['id']}").status_code == 404, path


@pytest.mark.asyncio
async def test_mutations_on_foreign_resources_return_404(two_tenants):
    app, alice_session, _alice_acc, bob_acc, challenge = two_tenants
    with client_for(app, alice_session) as client:
        assert client.patch(f"/api/accounts/{bob_acc['id']}", json={"display_name": "hi"}).status_code == 404
        assert client.get(f"/api/oxygen-challenges/{challenge['id']}").status_code == 404
        assert client.patch(f"/api/oxygen-challenges/{challenge['id']}", json={"label": "x"}).status_code == 404
        assert client.delete(f"/api/oxygen-challenges/{challenge['id']}").status_code == 404
        assert client.post(
            "/api/oxygen-challenges",
            json={"start_time": "2026-07-02T02:00:00Z", "account_id": bob_acc["id"]},
        ).status_code == 404


@pytest.mark.asyncio
async def test_session_data_excludes_other_tenants(two_tenants):
    app, alice_session, alice_acc, bob_acc, _bob_challenge = two_tenants
    store = app.state.owlet_state["store"]
    alice_challenge = await store.create_oxygen_challenge(
        "2026-07-02T00:10:00Z", end_time="2026-07-02T00:20:00Z", account_id=alice_acc["id"]
    )
    # Bob's challenge overlaps Alice's reading, but must not remove it from her stats.
    await store.create_oxygen_challenge(
        "2026-07-02T01:00:00Z", end_time="2026-07-02T01:05:00Z", account_id=bob_acc["id"]
    )
    for account in (alice_acc, bob_acc):
        await store.insert_custom_notification(
            account_id=account["id"],
            device_serial=f"SOCK{account['id']}",
            recorded_at="2026-07-02T01:00:00+00:00",
            event_type="test",
            severity="info",
            title=account["email"],
            message="Private notification",
        )
    paths = (
        "devices", "readings", "summary", "insights", "rollups", "notifications",
        "oxygen-challenges", f"oxygen-challenges/{alice_challenge['id']}", "widget",
    )
    with client_for(app, alice_session) as client:
        expected = {}
        for path in paths:
            response = client.get(f"/api/{path}")
            assert response.status_code == 200, path
            expected[path] = response.json()

        assert {d["serial"] for d in expected["devices"]["devices"]} == {f"SOCK{alice_acc['id']}"}
        assert {r["heart_rate"] for r in expected["readings"]} == {110}
        assert expected["summary"]["count"] == 1
        assert expected["widget"]["heart_rate"] == 110
        assert expected["widget"]["notification_count"] == 1
        assert expected["notifications"]["total"] == 1
        assert expected["oxygen-challenges"]["total"] == 1


@pytest.mark.asyncio
async def test_session_user_without_accounts_sees_nothing(two_tenants):
    app, _alice_session, _alice_acc, bob_acc, bob_challenge = two_tenants
    _owner, session = await make_user(app.state.auth_store, "empty@example.test")
    await app.state.owlet_state["store"].insert_custom_notification(
        account_id=bob_acc["id"],
        device_serial=f"SOCK{bob_acc['id']}",
        recorded_at="2026-07-02T01:00:00+00:00",
        event_type="test",
        severity="info",
        title="Bob's private notification",
        message="Must stay private",
    )
    with client_for(app, session) as client:
        assert client.get("/api/devices").json() == {"devices": []}
        assert client.get("/api/readings").json() == []
        assert client.get("/api/summary").json()["count"] == 0
        assert client.get("/api/insights").json()["latest"] is None
        assert client.get("/api/rollups").json()["rollups"] == []
        for path in ("notifications", "oxygen-challenges"):
            response = client.get(f"/api/{path}")
            assert response.status_code == 200, path
            assert response.json()["items"] == [], path
            assert response.json()["total"] == 0, path
        widget = client.get("/api/widget").json()
        assert widget["heart_rate"] is None
        assert widget["notification_count"] == 0
        assert client.get(
            f"/api/oxygen-challenges/{bob_challenge['id']}"
        ).status_code == 404
