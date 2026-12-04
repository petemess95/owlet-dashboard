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
async def test_share_link_with_several_users_is_disabled_until_owner_is_set(two_tenants, caplog):
    app, alice_session, alice_acc, bob_acc, bob_challenge = two_tenants
    store = app.state.owlet_state["store"]
    token = "share-token-with-enough-length"
    app.state.settings.owlet_share_token = token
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
    with client_for(app) as client:
        for path in paths:
            assert client.get(f"/share/{token}/api/{path}").status_code == 404, path
        warnings = [r for r in caplog.records if "this server has several users" in r.message]
        assert len(warnings) == 1
        assert "OWLET_SHARE_USER_EMAIL" in warnings[0].message

        client.cookies.set("owlet_session", alice_session)
        expected = {}
        for path in paths:
            response = client.get(f"/api/{path}")
            assert response.status_code == 200, path
            expected[path] = response.json()
        client.cookies.clear()
        app.state.settings.owlet_share_user_email = "  ALICE@EXAMPLE.TEST  "
        for path in paths:
            response = client.get(f"/share/{token}/api/{path}")
            assert response.status_code == 200, path
            assert response.json() == expected[path], path

        assert {d["serial"] for d in expected["devices"]["devices"]} == {f"SOCK{alice_acc['id']}"}
        assert {r["heart_rate"] for r in expected["readings"]} == {110}
        assert expected["summary"]["count"] == 1
        assert expected["widget"]["heart_rate"] == 110
        assert expected["widget"]["notification_count"] == 1
        assert expected["notifications"]["total"] == 1
        assert expected["oxygen-challenges"]["total"] == 1
        assert client.get(
            f"/share/{token}/api/oxygen-challenges/{bob_challenge['id']}"
        ).status_code == 404
        assert client.get(
            f"/share/{token}/api/readings?device=SOCK{bob_acc['id']}&account={bob_acc['id']}"
        ).json() == []
        assert client.get(
            f"/share/{token}/api/widget?device=SOCK{bob_acc['id']}"
        ).json()["heart_rate"] is None


@pytest.mark.asyncio
async def test_share_link_owner_without_accounts_sees_nothing(two_tenants):
    app, _alice_session, _alice_acc, bob_acc, bob_challenge = two_tenants
    _owner, session = await make_user(app.state.auth_store, "empty@example.test")
    token = "share-token-with-enough-length"
    app.state.settings.owlet_share_token = token
    app.state.settings.owlet_share_user_email = "empty@example.test"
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
        for prefix in ("", f"/share/{token}"):
            assert client.get(f"{prefix}/api/devices").json() == {"devices": []}
            assert client.get(f"{prefix}/api/readings").json() == []
            assert client.get(f"{prefix}/api/summary").json()["count"] == 0
            assert client.get(f"{prefix}/api/insights").json()["latest"] is None
            assert client.get(f"{prefix}/api/rollups").json()["rollups"] == []
            for path in ("notifications", "oxygen-challenges"):
                response = client.get(f"{prefix}/api/{path}")
                assert response.status_code == 200, path
                assert response.json()["items"] == [], path
                assert response.json()["total"] == 0, path
            widget = client.get(f"{prefix}/api/widget").json()
            assert widget["heart_rate"] is None
            assert widget["notification_count"] == 0
            assert client.get(
                f"{prefix}/api/oxygen-challenges/{bob_challenge['id']}"
            ).status_code == 404
            client.cookies.clear()


@pytest.mark.asyncio
async def test_share_link_with_unknown_owner_is_disabled_and_warns_once(two_tenants, caplog):
    app, _session, _alice_acc, _bob_acc, _challenge = two_tenants
    token = "share-token-with-enough-length"
    app.state.settings.owlet_share_token = token
    app.state.settings.owlet_share_user_email = "missing@example.test"
    with client_for(app) as client:
        for path in ("devices", "readings", "widget"):
            assert client.get(f"/share/{token}/api/{path}").status_code == 404, path
    warnings = [r for r in caplog.records if "matches no user; share link disabled" in r.message]
    assert len(warnings) == 1
    assert "missing@example.test" in warnings[0].message


@pytest.mark.asyncio
async def test_legacy_share_link_scopes_itself_as_users_are_created(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    await store.init()
    account = await store.create_account(email="legacy-sock@example.test")
    await store.insert_reading(
        normalize_reading(
            {"heart_rate": 120, "oxygen_saturation": 98, "last_updated": "2026-07-02T01:00:00Z"},
            "LEGACY",
        ),
        account_id=account["id"],
    )
    auth = AuthStore(store.db_path)
    token = "share-token-with-enough-length"
    app = create_app(
        store=store, settings=_settings_for(owlet_share_token=token),
        start_poller=False, auth_store=auth,
    )
    with client_for(app) as client:
        assert await auth.list_user_ids() == []
        assert client.get(f"/share/{token}/api/readings").json()[0]["device_serial"] == "LEGACY"
        owner, _session = await make_user(auth, "owner@example.test")
        assert await auth.list_user_ids() == [owner["id"]]
        devices = client.get(f"/share/{token}/api/devices").json()["devices"]
        assert [d["serial"] for d in devices] == ["LEGACY"]
        await make_user(auth, "second@example.test")
        assert client.get(f"/share/{token}/api/readings").status_code == 404
