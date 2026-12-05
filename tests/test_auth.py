from app.ratelimit import RateLimiter
from tests.conftest import client_for


def test_rate_limiter_sliding_window():
    clock = {"now": 0.0}
    limiter = RateLimiter(clock=lambda: clock["now"])
    assert all(limiter.allow("k", max_hits=3, window_seconds=60) for _ in range(3))
    assert limiter.allow("k", max_hits=3, window_seconds=60) is False
    assert limiter.allow("other", max_hits=3, window_seconds=60) is True
    clock["now"] = 61.0
    assert limiter.allow("k", max_hits=3, window_seconds=60) is True


def test_rate_limiter_sweeps_idle_keys():
    clock = {"now": 0.0}
    limiter = RateLimiter(clock=lambda: clock["now"], sweep_every=10)
    for i in range(9):
        limiter.allow(f"ip-{i}", max_hits=5, window_seconds=60)
    assert len(limiter) == 9
    # Within the window nothing is dropped, even on a sweep call.
    clock["now"] = 30.0
    limiter.allow("busy", max_hits=5, window_seconds=60)  # 10th call: sweep
    assert len(limiter) == 10
    # Past the largest window, the next sweep drops every idle key.
    clock["now"] = 100.0
    for _ in range(10):
        limiter.allow("busy", max_hits=50, window_seconds=60)
    assert len(limiter) == 1
    # A swept key starts over with a clean window.
    assert limiter.allow("ip-0", max_hits=1, window_seconds=60) is True


def test_rate_limiter_sweep_respects_the_largest_window():
    clock = {"now": 0.0}
    limiter = RateLimiter(clock=lambda: clock["now"], sweep_every=1)
    limiter.allow("login", max_hits=5, window_seconds=900)
    clock["now"] = 120.0
    limiter.allow("other", max_hits=5, window_seconds=60)
    # "login" is idle for 120 s, past the 60 s window but inside 900 s: kept.
    assert len(limiter) == 2
    clock["now"] = 2000.0
    limiter.allow("other", max_hits=5, window_seconds=60)
    assert len(limiter) == 1


def test_rate_limiter_denied_key_with_zero_limit_is_not_kept():
    limiter = RateLimiter(clock=lambda: 0.0)
    assert limiter.allow("k", max_hits=0, window_seconds=60) is False
    assert len(limiter) == 0


def test_signup_login_logout_flow(app_bundle):
    app, _store, _auth = app_bundle
    with client_for(app) as client:
        landing = client.get("/", follow_redirects=False)
        assert landing.status_code == 303 and landing.headers["location"] == "/login"
        assert client.get("/login").status_code == 200
        assert client.get("/api/readings").status_code == 401

        response = client.post(
            "/auth/signup",
            data={"email": "parent@example.com", "password": "hunter22"},
            follow_redirects=False,
        )
        assert response.status_code == 303 and response.headers["location"] == "/"
        # no linked accounts yet -> onboarding page instead of the dashboard
        assert "link your owlet sock" in client.get("/").text.lower()
        assert client.get("/api/readings").status_code == 200

        assert client.post("/auth/logout", follow_redirects=False).status_code == 303
        assert client.get("/api/readings").status_code == 401

        # log back in
        response = client.post(
            "/auth/login",
            data={"email": "parent@example.com", "password": "hunter22"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert client.get("/api/readings").status_code == 200


def test_signup_disabled_with_existing_user(app_bundle, monkeypatch):
    from app.config import Settings

    monkeypatch.setenv("ALLOW_SIGNUP", "false")
    app, *_ = app_bundle
    app.state.settings.allow_signup = Settings(_env_file=None).allow_signup
    assert app.state.settings.allow_signup is False
    with client_for(app) as client:
        first = client.post(
            "/auth/signup",
            data={"email": "parent@example.com", "password": "hunter22"},
            follow_redirects=False,
        )
        assert first.status_code == 303 and first.headers["location"] == "/"
        client.post("/auth/logout", follow_redirects=False)

        form = client.get("/signup", follow_redirects=False)
        assert form.status_code == 303 and form.headers["location"] == "/login"
        blocked = client.post(
            "/auth/signup",
            data={"email": "other@example.com", "password": "hunter22"},
            follow_redirects=False,
        )
        assert blocked.status_code == 403
        assert blocked.json() == {"detail": "Sign-ups are turned off on this server"}
        login = client.get("/login")
        assert login.status_code == 200
        assert 'href="/signup"' not in login.text
        signed_in = client.post(
            "/auth/login",
            data={"email": "parent@example.com", "password": "hunter22"},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303 and signed_in.headers["location"] == "/"


def test_signup_disabled_allows_first_user(app_bundle):
    app, *_ = app_bundle
    app.state.settings.allow_signup = False
    with client_for(app) as client:
        assert client.get("/signup").status_code == 200
        assert 'href="/signup"' in client.get("/login").text
        response = client.post(
            "/auth/signup",
            data={"email": "parent@example.com", "password": "hunter22"},
            follow_redirects=False,
        )
        assert response.status_code == 303 and response.headers["location"] == "/"
        assert client.get("/api/me").json()["email"] == "parent@example.com"


def test_signup_validation_and_login_failures(app_bundle):
    app, *_ = app_bundle
    app.state.settings.allow_signup = True  # needs sign-ups after the first user
    with client_for(app) as client:
        short = client.post(
            "/auth/signup", data={"email": "a@b.c", "password": "short"}, follow_redirects=False
        )
        assert "error" in short.headers["location"]
        client.post("/auth/signup", data={"email": "a@b.c", "password": "hunter22"})
        duplicate = client.post(
            "/auth/signup", data={"email": "a@b.c", "password": "hunter22"}, follow_redirects=False
        )
        assert "error" in duplicate.headers["location"]
        wrong = client.post(
            "/auth/login", data={"email": "a@b.c", "password": "nope"}, follow_redirects=False
        )
        assert "error" in wrong.headers["location"]


def test_change_email_and_password(app_bundle):
    app, *_ = app_bundle
    app.state.settings.allow_signup = True  # needs sign-ups after the first user
    with client_for(app) as client:
        client.post("/auth/signup", data={"email": "parent@example.com", "password": "hunter22"})

        # wrong current password -> rejected, nothing changes
        rejected = client.post(
            "/auth/change-email",
            json={"current_password": "nope", "email": "new@example.com"},
        )
        assert rejected.status_code == 403

        # email change
        changed = client.post(
            "/auth/change-email",
            json={"current_password": "hunter22", "email": "New@Example.com"},
        )
        assert changed.status_code == 200 and changed.json()["email"] == "new@example.com"
        assert client.get("/api/me").json()["email"] == "new@example.com"

        # a second signed-in device...
        with client_for(app) as other:
            other.post(
                "/auth/login", data={"email": "new@example.com", "password": "hunter22"}
            )
            assert other.get("/api/readings").status_code == 200

            # ...gets signed out when the password changes here
            weak = client.post(
                "/auth/change-password",
                json={"current_password": "hunter22", "new_password": "short"},
            )
            assert weak.status_code == 400
            changed = client.post(
                "/auth/change-password",
                json={"current_password": "hunter22", "new_password": "hunter2222"},
            )
            assert changed.status_code == 200
            assert changed.json()["other_sessions_signed_out"] == 1
            assert other.get("/api/readings").status_code == 401   # kicked
        assert client.get("/api/readings").status_code == 200       # this session survives

        # old password dead, new one works
        with client_for(app) as fresh:
            old = fresh.post(
                "/auth/login",
                data={"email": "new@example.com", "password": "hunter22"},
                follow_redirects=False,
            )
            assert "error" in old.headers["location"]
            good = fresh.post(
                "/auth/login",
                data={"email": "new@example.com", "password": "hunter2222"},
                follow_redirects=False,
            )
            assert good.headers["location"] == "/"

        # duplicate email is a conflict
        with client_for(app) as second_user:
            second_user.post("/auth/signup", data={"email": "b@example.com", "password": "hunter22"})
            conflict = second_user.post(
                "/auth/change-email",
                json={"current_password": "hunter22", "email": "new@example.com"},
            )
            assert conflict.status_code == 409


def test_login_rate_limited(app_bundle):
    app, *_ = app_bundle
    with client_for(app) as client:
        for _ in range(10):
            client.post("/auth/login", data={"email": "x@y.z", "password": "wrong"})
        response = client.post(
            "/auth/login", data={"email": "x@y.z", "password": "wrong"}, follow_redirects=False
        )
        assert response.status_code == 429


def test_desktop_mode_needs_no_login(tmp_path):
    from app.auth_store import AuthStore
    from app.main import create_app
    from app.store import ReadingStore
    from tests.conftest import test_settings

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    app = create_app(
        store=store,
        settings=test_settings(desktop_mode=True, database_path=str(tmp_path / "owlet.sqlite3")),
        start_poller=False,
        auth_store=auth,
    )
    with client_for(app) as client:
        client.post("/desktop/use-local", follow_redirects=False)  # past the launcher
        # no session cookie, no login — every request is the local admin
        assert client.get("/api/readings").status_code == 200
        assert client.get("/api/me").json()["email"] == "admin"
        landing = client.get("/login", follow_redirects=False)
        assert landing.status_code == 303 and landing.headers["location"] == "/"
        # local mode -> straight to onboarding, never a sign-in page
        assert "link your owlet sock" in client.get("/").text.lower()


def test_desktop_mode_rejects_foreign_host_headers(tmp_path, app_bundle):
    from app.auth_store import AuthStore
    from app.main import create_app
    from app.store import ReadingStore
    from tests.conftest import test_settings

    store = ReadingStore(tmp_path / "desktop.sqlite3")
    app = create_app(
        store=store,
        settings=test_settings(desktop_mode=True, database_path=str(store.db_path)),
        start_poller=False,
        auth_store=AuthStore(store.db_path),
    )
    with client_for(app) as client:
        assert client.get("/api/health").status_code == 200
        for host in ("localhost:8877", "[::1]:8877", "127.0.0.1", "LOCALHOST", "[::1]"):
            assert client.get("/api/health", headers={"host": host}).status_code == 200
        for host in ("evil.example:8877", "localhost.evil.example:8877", "127.0.0.1.evil.example", ""):
            response = client.get("/api/health", headers={"host": host})
            assert response.status_code == 403
            assert response.json() == {"detail": "Host not allowed"}
        assert client.get("/api/readings", headers={"host": "evil.example:8877"}).status_code == 403

    hosted_app, *_ = app_bundle
    with client_for(hosted_app) as client:
        assert client.get("/api/health", headers={"host": "evil.example"}).status_code == 200


def test_desktop_host_guard_checks_mode_per_request(app_bundle):
    app, *_ = app_bundle
    with client_for(app) as client:
        headers = {"host": "evil.example:8877"}
        assert client.get("/api/health", headers=headers).status_code == 200
        app.state.settings.desktop_mode = True
        assert client.get("/api/health", headers=headers).status_code == 403
        assert client.get("/api/health").status_code == 200
        app.state.settings.desktop_mode = False
        assert client.get("/api/health", headers=headers).status_code == 200


def test_desktop_launcher_and_remote_connect(tmp_path, monkeypatch):
    import app.main as main_module
    from app.auth_store import AuthStore
    from app.main import create_app
    from app.store import ReadingStore
    from tests.conftest import test_settings

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    settings = test_settings(desktop_mode=True, database_path=str(tmp_path / "owlet.sqlite3"))
    app = create_app(store=store, settings=settings, start_poller=False, auth_store=auth)

    with client_for(app) as client:
        # first run -> launcher, not onboarding
        home = client.get("/")
        assert "How do you want to use this app?" in home.text

        # unreachable server is rejected, no config written
        async def _fail(url):
            return False

        monkeypatch.setattr(main_module, "_probe_owlet_instance", _fail)
        bad = client.post("/desktop/connect", json={"url": "https://nope.example"})
        assert bad.status_code == 400
        assert "How do you want to use this app?" in client.get("/").text

        # a reachable Owlet instance is saved; home then bounces to it
        async def _ok(url):
            return True

        monkeypatch.setattr(main_module, "_probe_owlet_instance", _ok)
        good = client.post("/desktop/connect", json={"url": "https://owlet.example/"})
        assert good.status_code == 200 and good.json()["url"] == "https://owlet.example"
        redirect = client.get("/")
        assert "owlet.example" in redirect.text and "location.replace" in redirect.text

        # switching to local clears the remote and returns to normal onboarding
        client.post("/desktop/use-local", follow_redirects=False)
        assert "link your owlet sock" in client.get("/").text.lower()

        # reset (what logout does) drops the choice and returns to the launcher
        assert client.post("/desktop/reset").json() == {"ok": True}
        assert "How do you want to use this app?" in client.get("/").text


def test_desktop_routes_are_404_off_desktop(app_bundle):
    app, *_ = app_bundle  # hosted mode
    with client_for(app) as client:
        assert client.post("/desktop/connect", json={"url": "https://x"}).status_code == 404
        assert client.post("/desktop/use-local", follow_redirects=False).status_code == 404
        assert client.post("/desktop/reset").status_code == 404
        bounced = client.get("/desktop", follow_redirects=False)
        assert bounced.status_code == 303 and bounced.headers["location"] == "/"


def test_seed_default_admin_flag(tmp_path):
    from app.auth_store import AuthStore
    from app.main import create_app
    from app.store import ReadingStore
    from tests.conftest import test_settings

    store = ReadingStore(tmp_path / "owlet.sqlite3")
    auth = AuthStore(store.db_path)
    app = create_app(
        store=store,
        settings=test_settings(seed_default_admin=True),
        start_poller=False,
        auth_store=auth,
    )
    with client_for(app) as client:
        response = client.post(
            "/auth/login", data={"email": "admin", "password": "password"}, follow_redirects=False
        )
        assert response.status_code == 303 and response.headers["location"] == "/"
        assert client.get("/api/readings").status_code == 200


def test_no_seed_without_flag(app_bundle):
    app, *_ = app_bundle
    with client_for(app) as client:
        response = client.post(
            "/auth/login", data={"email": "admin", "password": "password"}, follow_redirects=False
        )
        assert "error" in response.headers["location"]


def test_desktop_mode_switches_copy_and_stores_owlet_password(tmp_path):
    import asyncio

    from app.auth_store import AuthStore
    from app.main import create_app
    from app.store import ReadingStore
    from tests.conftest import make_user, test_settings

    loop = asyncio.new_event_loop()
    try:
        store = ReadingStore(tmp_path / "owlet.sqlite3")
        loop.run_until_complete(store.init())
        auth = AuthStore(store.db_path)
        user, session = loop.run_until_complete(make_user(auth, "parent@example.com"))
        app = create_app(
            store=store,
            settings=test_settings(desktop_mode=True, database_path=str(tmp_path / "owlet.sqlite3")),
            start_poller=False,
            auth_store=auth,
        )
        with client_for(app, session) as client:
            client.post("/desktop/use-local", follow_redirects=False)  # past the launcher
            assert "stored only on this computer" in client.get("/").text
        with client_for(app) as anon:
            # desktop mode has no login at all — /login bounces straight home
            bounced = anon.get("/login", follow_redirects=False)
            assert bounced.status_code == 303 and bounced.headers["location"] == "/"

        # store keeps the password column private: not exposed through the API
        account = loop.run_until_complete(
            store.create_account(email="sock@x.y", user_id=user["id"], owlet_password="secret-pw")
        )
        assert (
            loop.run_until_complete(store.get_account(account["id"]))["owlet_password"] == "secret-pw"
        )
        with client_for(app, session) as client:
            payload = client.get("/api/accounts").json()["accounts"]
            target = next(item for item in payload if item["id"] == account["id"])
            assert "owlet_password" not in target
    finally:
        loop.close()


def test_hosted_mode_keeps_never_store_promise(app_bundle):
    app, _store, auth = app_bundle
    with client_for(app) as client:
        assert "never stored" in client.get("/login").text


# Final release P0-11: safe defaults.

def test_signup_is_off_by_default():
    from app.config import Settings

    assert Settings(_env_file=None).allow_signup is False


def test_desktop_sidecar_ignores_stray_host_and_port(monkeypatch, tmp_path):
    import importlib.util
    import os
    from pathlib import Path

    import uvicorn

    import app.main

    spec = importlib.util.spec_from_file_location(
        "server_entry", Path(__file__).resolve().parents[1] / "desktop" / "server_entry.py"
    )
    server_entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server_entry)
    for name, value in (("HOST", "0.0.0.0"), ("PORT", "9999"), ("OWLET_DESKTOP", "0"),
                        ("SEED_DEFAULT_ADMIN", "false"), ("LOCALAPPDATA", str(tmp_path))):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "owlet.sqlite3"))
    ran = {}
    monkeypatch.setattr(uvicorn, "run", lambda _app, **kw: ran.update(kw))
    monkeypatch.setattr(app.main, "create_app", lambda: object())
    monkeypatch.setattr(server_entry, "_opt_out_of_power_throttling", lambda: None)
    server_entry.main()
    assert (ran["host"], ran["port"]) == ("127.0.0.1", server_entry.DESKTOP_PORT)
    assert os.environ["OWLET_DESKTOP"] == "1" and os.environ["SEED_DEFAULT_ADMIN"] == "true"
