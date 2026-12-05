from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path as FilePath
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Body, Depends, FastAPI, Form, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

from app import auth_pages, widget_page
from app.alerts import (
    ALERTS,
    ASLEEP_STATES,
    AWAKE_STATE,
    SNOOZE_MAX_SECONDS,
    SNOOZE_MIN_SECONDS,
    SNOOZE_SECONDS,
    STALE_MAX_SECONDS,
    STALE_MIN_SECONDS,
    STALE_SECONDS,
    clamp_setting_seconds,
    effective_stale_after,
    monotonic_now,
    resolve_alert_timing,
)
from app.alerts import _iso as alert_iso
from app.analytics import (
    O2_THRESHOLD_MAX,
    O2_THRESHOLD_MIN,
    build_insights,
    build_rollups,
    duration_cap,
    resolve_o2_thresholds,
)
from app.auth_routes import current_user, require_user
from app.auth_routes import router as auth_router
from app.auth_store import AuthStore
from app.config import Settings, valid_share_token
from app.dashboard import render_dashboard
from app.night_page import render_night_page
from app.now_page import render_now_page
from app.owlet_client import OwletClient
from app.oxygen_challenges import parse_time
from app.poller import Poller, build_account_poller, create_account_poller, create_owlet_poller
from app.pwa import MANIFEST, SERVICE_WORKER_JS
from app.quality import is_offline_reading
from app.ratelimit import RateLimiter
from app.rhythms_page import render_rhythms_page
from app.security import hash_password
from app.store import ReadingStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)
STATIC_DIR = FilePath(__file__).parent / "static"
_FONT_NAME = re.compile(r"[a-z0-9-]+\.woff2")
# Page CSS/JS moved out of the Python page modules (app/static/pages/).
_PAGE_ASSET = re.compile(r"[a-z0-9_-]+\.(css|js)")
_PAGE_ASSET_TYPES = {"css": "text/css", "js": "application/javascript; charset=utf-8"}
# Pinned chart libraries (app/static/vendor/README.md), served instead of a CDN.
_VENDOR_FILES = frozenset({"chart.umd.min.js", "hammer.min.js", "chartjs-plugin-zoom.min.js"})
JSON_BODY = Body(default_factory=dict)
# The desktop sidecar is only ever addressed by loopback names; anything
# else is a DNS-rebinding page and must not inherit desktop's implicit admin.
DESKTOP_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})


def _host_name(host_header: str) -> str:
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:8877
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def _finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _challenge_time(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail=f"{field} is required")
    try:
        moment = parse_time(value.strip())
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid {field}") from exc
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _app_version() -> str:
    """Installed package version, for the health check / UI version badge.

    The container installs the package (``pip install .``), so this reflects the
    running build. In the frozen desktop sidecar the metadata may be absent —
    that's fine, the desktop shell injects its own (authoritative) version.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("owlet-dashboard")
    except PackageNotFoundError:
        return "dev"


def _desktop_config_path(settings: Settings) -> FilePath:
    return FilePath(settings.database_path).parent / "desktop-config.json"


def _read_desktop_config(settings: Settings) -> dict[str, object]:
    try:
        return json.loads(_desktop_config_path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_desktop_config(settings: Settings, data: dict[str, object]) -> None:
    path = _desktop_config_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


async def _probe_owlet_instance(url: str) -> bool:
    """Confirm a URL is a reachable Owlet Dashboard before we point the window
    at it. Server-side (no browser CORS) via stdlib, off the event loop."""
    import urllib.request

    def _get() -> bool:
        req = urllib.request.Request(
            url.rstrip("/") + "/api/health", headers={"User-Agent": "owlet-desktop"}
        )
        with urllib.request.urlopen(req, timeout=6) as resp:  # noqa: S310 - user-entered URL
            return bool(json.loads(resp.read().decode("utf-8")).get("ok"))

    try:
        return await asyncio.to_thread(_get)
    except Exception:
        return False


class AlertTestBody(BaseModel):
    level: Literal["amber", "red", "none"]
    seconds: int | None = None


def _reading_response(row, *, include_raw: bool = False) -> dict[str, object]:
    """Serialize a reading for dashboard use, zeroing stale no-signal vitals.

    Owlet can hold the last HR/O₂ values while explicitly reporting sock disconnect/off.
    Keep the raw payload unchanged for debugging, but make graph/table points read as zero
    so the no-signal segment does not look like valid physiological data.
    """

    payload = row.model_dump(mode="json", exclude=None if include_raw else {"raw"})
    if is_offline_reading(row):
        payload["heart_rate"] = 0
        payload["oxygen_saturation"] = 0
        payload["movement"] = 0
        payload["movement_bucket"] = 0
        payload["oxygen_10_av"] = 0
    return payload


def create_app(
    store: ReadingStore | None = None,
    settings: Settings | None = None,
    start_poller: bool = True,
    auth_store: AuthStore | None = None,
) -> FastAPI:
    settings = settings or Settings()
    if settings.owlet_share_token and valid_share_token(settings.owlet_share_token) is None:
        logger.warning(
            "OWLET_SHARE_TOKEN is blank, too short, or uses a placeholder value; anonymous sharing is disabled"
        )
    store = store or ReadingStore(settings.database_path)
    auth_store = auth_store or AuthStore(settings.database_path)
    state: dict[str, object] = {"store": store}
    share_warned: set[str] = set()
    rollup_cache: dict[tuple, tuple[float, dict]] = {}
    account_lock = asyncio.Lock()

    def is_remote_mode() -> bool:
        return bool(settings.desktop_mode and _read_desktop_config(settings).get("backend"))

    async def _stop_all_pollers() -> None:
        live = state.get("pollers")
        pollers = list(live) if isinstance(live, list) else []
        state["pollers"] = []
        for poller in pollers:
            await poller.stop()
        live_clients = state.get("clients")
        clients = list(live_clients) if isinstance(live_clients, list) else []
        state["clients"] = []
        for client in clients:
            try:
                await client.close()
            except Exception:
                logger.exception("Could not close an Owlet client")
        ALERTS.clear_all_silence()

    async def _start_local_pollers() -> None:
        if not start_poller or is_remote_mode():
            return
        pollers: list[Poller] = state.setdefault("pollers", [])  # type: ignore[assignment]
        clients: list[OwletClient] = state.setdefault("clients", [])  # type: ignore[assignment]
        running_ids = {getattr(p, "account_id", None) for p in pollers}
        accounts = await store.list_accounts()
        token_accounts = [
            account
            for account in accounts
            if account.get("status") != "disconnected"
            and (account.get("refresh_token") or account.get("owlet_password"))
        ]
        if token_accounts:
            for account in token_accounts:
                if int(account["id"]) in running_ids:
                    continue
                try:
                    poller, client = await create_account_poller(
                        store=store,
                        account=account,
                        interval_seconds=int(
                            account.get("poll_interval_seconds") or settings.poll_interval_seconds
                        ),
                        password=account.get("owlet_password"),
                    )
                    poller.client = client
                    poller.start()
                    pollers.append(poller)
                    clients.append(client)
                except Exception:
                    logger.exception("Could not start Owlet poller for account_id=%s", account.get("id"))
        elif settings.has_owlet_credentials and not pollers:
            try:
                # Bind to the stored account with this email; never take over
                # another account. Create one only when none matches.
                env_email = (settings.owlet_email or "").strip()
                matches = [
                    a for a in accounts if (a.get("email") or "").strip().lower() == env_email.lower()
                ]
                if len(matches) > 1:
                    logger.warning(
                        "OWLET_EMAIL matches %d stored accounts (ids %s); not collecting with it",
                        len(matches), ", ".join(str(a["id"]) for a in matches),
                    )
                    return
                if matches and matches[0].get("status") == "disconnected":
                    logger.warning(
                        "OWLET_EMAIL matches account_id=%s, which was disconnected; not collecting with it",
                        matches[0]["id"],
                    )
                    return
                if matches:
                    default_account_id = int(matches[0]["id"])
                else:
                    default_account_id = int((await store.create_account(
                        email=env_email,
                        region=settings.owlet_region,
                        display_name=env_email or "Owlet account",
                    ))["id"])
                poller, client = await create_owlet_poller(
                    store=store,
                    email=settings.owlet_email or "",
                    password=settings.owlet_password or "",
                    region=settings.owlet_region,
                    interval_seconds=settings.poll_interval_seconds,
                    account_id=default_account_id,
                )
                poller.client = client
                poller.start()
                pollers.append(poller)
                clients.append(client)
            except Exception:
                logger.exception("Could not start Owlet poller")
        elif not pollers:
            logger.warning("No Owlet token account or OWLET_EMAIL/OWLET_PASSWORD set; dashboard will show stored data only")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await store.init(run_backfills=False)
        await auth_store.init()
        if settings.seed_default_admin and await auth_store.get_user_by_email("admin") is None:
            await auth_store.create_user("admin", hash_password("password"))
            logger.warning(
                "Seeded default login admin/password (SEED_DEFAULT_ADMIN=true). "
                "Do NOT expose this instance publicly with this flag on."
            )
        # When the desktop app is pointed at a remote server it's a pure viewer —
        # a local collector here would just fight the remote for the Owlet token.
        await _start_local_pollers()
        backfill_task = asyncio.create_task(store.run_deferred_backfills(), name="owlet-backfill")
        try:
            yield
        finally:
            if not backfill_task.done():
                backfill_task.cancel()
            try:
                await backfill_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Deferred backfill task ended with an error")
            await _stop_all_pollers()

    app = FastAPI(title="Owlet History Server", lifespan=lifespan)
    app.state.owlet_state = state
    app.state.settings = settings
    app.state.auth_store = auth_store
    app.state.rate_limiter = RateLimiter()
    app.include_router(auth_router)

    @app.middleware("http")
    async def share_guard(request: Request, call_next):
        if request.url.path.startswith("/share/"):
            if _share_path_is_authorized(request.url.path, settings.owlet_share_token):
                return await call_next(request)
            return Response(status_code=404)
        return await call_next(request)

    @app.middleware("http")
    async def desktop_origin_guard(request: Request, call_next):
        # The shell sends no Origin. Browser/widget POSTs come from the local
        # sidecar; other origins must never inherit desktop's implicit admin.
        if settings.desktop_mode and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origins = request.headers.getlist("origin")
            allowed = {"http://127.0.0.1:8877", "http://localhost:8877"}
            if origins and (len(origins) != 1 or origins[0] not in allowed):
                return JSONResponse({"detail": "Origin not allowed"}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def desktop_host_guard(request: Request, call_next):
        if settings.desktop_mode and _host_name(request.headers.get("host", "")) not in DESKTOP_HOSTS:
            return JSONResponse({"detail": "Host not allowed"}, status_code=403)
        return await call_next(request)

    @app.get("/")
    async def home(request: Request):
        if settings.desktop_mode:
            cfg = _read_desktop_config(settings)
            if cfg.get("backend"):
                backend = str(cfg["backend"])
                if auth_pages.is_http_url(backend):
                    return HTMLResponse(auth_pages.desktop_redirect_page(backend))
                return HTMLResponse(auth_pages.desktop_launcher_page(
                    error="The saved server address isn't an http(s) URL. Choose again."
                ))
            if cfg.get("mode") != "local":  # first run — offer the launcher
                return HTMLResponse(auth_pages.desktop_launcher_page())
        user = await current_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=303)
        accounts = await store.list_accounts(user_id=user["id"])
        # A logged-out ("disconnected") account keeps its data but doesn't count
        # as linked — fall through to onboarding so the user can sign back in.
        if not any(a.get("status") != "disconnected" for a in accounts):
            return HTMLResponse(auth_pages.onboarding_page(desktop_mode=settings.desktop_mode))
        return HTMLResponse(render_now_page())

    @app.get("/desktop")
    async def desktop_launcher(request: Request):
        if not settings.desktop_mode:
            return RedirectResponse("/", status_code=303)
        cfg = _read_desktop_config(settings)
        backend = cfg.get("backend")
        return HTMLResponse(
            auth_pages.desktop_launcher_page(current_backend=str(backend) if backend else None)
        )

    @app.post("/desktop/use-local")
    async def desktop_use_local():
        if not settings.desktop_mode:
            raise HTTPException(status_code=404, detail="Not found")
        async with account_lock:
            _write_desktop_config(settings, {"mode": "local"})
            await _start_local_pollers()
        return RedirectResponse("/", status_code=303)

    @app.post("/desktop/reset")
    async def desktop_reset():
        """Clear the local/remote choice so the app returns to the launcher —
        used on logout, so signing out lands on the 'how do you want to use
        this app?' chooser rather than straight back on the local link page."""
        if not settings.desktop_mode:
            raise HTTPException(status_code=404, detail="Not found")
        async with account_lock:
            _write_desktop_config(settings, {})
            await _stop_all_pollers()
        return {"ok": True}

    @app.post("/desktop/connect")
    async def desktop_connect(payload: dict[str, object] = JSON_BODY):
        if not settings.desktop_mode:
            raise HTTPException(status_code=404, detail="Not found")
        url = str(payload.get("url") or "").strip().rstrip("/")
        if not auth_pages.is_http_url(url):
            raise HTTPException(status_code=400, detail="Enter a full http:// or https:// address")
        if not await _probe_owlet_instance(url):
            raise HTTPException(
                status_code=400, detail="Couldn't reach an Owlet Dashboard at that address"
            )
        async with account_lock:
            _write_desktop_config(settings, {"mode": "remote", "backend": url})
            await _stop_all_pollers()
        return {"ok": True, "url": url}

    @app.get("/data")
    async def data_workbench(request: Request):
        user = await current_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=303)
        accounts = await store.list_accounts(user_id=user["id"])
        if not any(a.get("status") != "disconnected" for a in accounts):
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(render_dashboard())

    @app.get("/night")
    async def night_report(request: Request):
        user = await current_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(render_night_page())

    @app.get("/rhythms")
    async def rhythms_report(request: Request):
        user = await current_user(request)
        if user is None:
            return RedirectResponse("/login", status_code=303)
        return HTMLResponse(render_rhythms_page())

    @app.get("/manifest.webmanifest")
    async def manifest() -> Response:
        return Response(
            json.dumps(MANIFEST),
            media_type="application/manifest+json",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/sw.js")
    async def service_worker() -> Response:
        return Response(
            SERVICE_WORKER_JS,
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/icon-{size}.png")
    async def icon(size: Literal["32", "180", "192", "512"]) -> FileResponse:
        return FileResponse(
            STATIC_DIR / f"icon-{size}.png",
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/favicon.ico")
    async def favicon() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "favicon.ico",
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/theme.css")
    async def theme_css() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "theme.css",
            media_type="text/css",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/insights.js")
    async def insights_js() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "insights.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/static/pages/{name}")
    async def page_asset(name: str) -> FileResponse:
        # Public like /theme.css: page code only, no data. Share pages and the
        # sign-in pages load it without a session. Strict name match, so no
        # path traversal; anything not on disk is a 404.
        match = _PAGE_ASSET.fullmatch(name)
        path = STATIC_DIR / "pages" / name
        if not match or not path.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(
            path,
            media_type=_PAGE_ASSET_TYPES[match.group(1)],
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/static/vendor/{name}")
    async def vendor_asset(name: str) -> FileResponse:
        # Public like /fonts: library code only. Exact allow-list, so no traversal.
        if name not in _VENDOR_FILES:
            raise HTTPException(status_code=404)
        return FileResponse(
            STATIC_DIR / "vendor" / name,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/logo.svg")
    async def logo() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "logo.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/fonts/{name}")
    async def bundled_font(name: str) -> FileResponse:
        if not _FONT_NAME.fullmatch(name) or not (STATIC_DIR / "fonts" / name).is_file():
            raise HTTPException(status_code=404)
        return FileResponse(
            STATIC_DIR / "fonts" / name,
            media_type="font/woff2",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/preview-today.png")
    async def preview_today() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "preview-today.png",
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/share/{token}", response_class=HTMLResponse)
    async def shared_dashboard(token: str = Path(min_length=20)) -> str:
        _require_share_token(token, settings)
        return render_dashboard(api_base=f"/share/{token}", share_mode=True)

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, object]:
        payload = {
            "ok": True,
            "collecting": bool(state.get("pollers")),
            "has_credentials": settings.has_owlet_credentials,
            "desktop_mode": settings.desktop_mode,
            "version": _app_version(),
        }
        if await current_user(request) is not None:
            payload["database_path"] = str(settings.database_path)
        return payload

    @app.get("/share/{token}/api/health")
    async def shared_health(token: str = Path(min_length=20)) -> dict[str, object]:
        _require_share_token(token, settings)
        return {
            "ok": True,
            "collecting": bool(state.get("pollers")),
            "has_credentials": False,
            "database_path": "shared read-only view",
        }

    @app.get("/api/me")
    async def me(user: dict = Depends(require_user)):
        return {"email": user["email"]}

    @app.get("/api/accounts")
    async def accounts(user: dict = Depends(require_user)):
        # Logged-out accounts stay in the DB (so re-linking reactivates them)
        # but are hidden from the picker — they're not connected.
        return {
            "accounts": [
                _public_account(account)
                for account in await store.list_accounts(user_id=user["id"])
                if account.get("status") != "disconnected"
            ]
        }

    @app.patch("/api/accounts/{account_id}")
    async def update_account(
        account_id: int = Path(ge=1),
        payload: dict[str, object] = JSON_BODY,
        user: dict = Depends(require_user),
    ):
        display_name = payload.get("display_name")
        dashboard_preferences = _public_dashboard_preferences_patch(payload.get("dashboard_preferences"))
        interval_raw = payload.get("poll_interval_seconds")
        poll_interval = (
            int(interval_raw)
            if isinstance(interval_raw, int | str) and str(interval_raw) in {"5", "10", "30", "60", "300"}
            else None
        )
        try:
            await store.get_account(account_id, user_id=user["id"])  # ownership check -> KeyError
            account = await store.update_account_preferences(
                account_id,
                display_name=str(display_name).strip() if isinstance(display_name, str) else None,
                dashboard_preferences=dashboard_preferences,
                poll_interval_seconds=poll_interval,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Account not found") from exc
        if poll_interval is not None:
            for poller in state.get("pollers", []):  # type: ignore[union-attr]
                if getattr(poller, "account_id", None) == account_id:
                    poller.interval_seconds = poll_interval
        return {"account": _public_account(account)}

    async def _scope(user: dict, account: int | None) -> list[int]:
        owned = [int(a["id"]) for a in await store.list_accounts(user_id=user["id"])]
        if account is None:
            return owned
        if account not in owned:
            raise HTTPException(status_code=404, detail="Not found")
        return [account]

    async def _share_scope() -> list[int] | None:
        """Accounts a share link may show. None = all (only before any user exists)."""
        email = (settings.owlet_share_user_email or "").strip()
        if email:
            owner = await auth_store.get_user_by_email(email)
            if owner is None:
                if "no-owner" not in share_warned:
                    share_warned.add("no-owner")
                    logger.warning(
                        "OWLET_SHARE_USER_EMAIL=%s matches no user; share link disabled", email
                    )
                raise HTTPException(status_code=404)
            user_id = int(owner["id"])
        else:
            ids = await auth_store.list_user_ids(limit=2)
            if not ids:
                return None
            if len(ids) > 1:
                if "several-users" not in share_warned:
                    share_warned.add("several-users")
                    logger.warning(
                        "OWLET_SHARE_TOKEN is set but this server has several users; set "
                        "OWLET_SHARE_USER_EMAIL to choose whose data the share link shows"
                    )
                raise HTTPException(status_code=404)
            user_id = ids[0]
        return [int(a["id"]) for a in await store.list_accounts(user_id=user_id)]

    async def _stop_account_pollers(account_id: int) -> None:
        live = state.setdefault("pollers", [])  # type: ignore[union-attr]
        clients = state.setdefault("clients", [])  # type: ignore[union-attr]
        for poller in [p for p in live if getattr(p, "account_id", None) == account_id]:
            await poller.stop()
            live.remove(poller)
            client = getattr(poller, "client", None)
            if client is not None:
                if client in clients:
                    clients.remove(client)
                try:
                    await client.close()
                except Exception:
                    logger.exception("Could not close the Owlet client for account_id=%s", account_id)

    async def _link_owlet_account(payload: dict[str, object], user: dict) -> dict:
        if not app.state.rate_limiter.allow(
            f"owlet-link:{user['id']}", max_hits=5, window_seconds=3600
        ):
            raise HTTPException(status_code=429, detail="Too many link attempts; try again later")
        email = str(payload.get("email") or "").strip()
        password = str(payload.get("password") or "")
        region = str(payload.get("region") or "world").strip() or "world"
        display_name = str(payload.get("display_name") or email or "Owlet account").strip()
        if not email or not password:
            raise HTTPException(status_code=400, detail="Owlet email and password are required")
        client: OwletClient | None = None
        try:
            client = OwletClient(email=email, password=password, region=region)
            await client.connect()
            client.discard_password()
            async with account_lock:
                # Re-linking the same Owlet login must refresh the existing account,
                # not spawn a duplicate that double-polls the same sock.
                existing = next(
                    (
                        a
                        for a in await store.list_accounts(user_id=user["id"])
                        if str(a.get("email") or "").strip().lower() == email.lower()
                    ),
                    None,
                )
                if existing is not None:
                    account_id = int(existing["id"])
                    await store.update_account_tokens(
                        account_id,
                        api_token=client.tokens.get("api_token"),
                        api_token_expiry=client.tokens.get("expiry"),
                        refresh_token=client.tokens.get("refresh"),
                        status="active",
                    )
                    await store.update_account_login(
                        account_id,
                        region=region,
                        owlet_password=password if settings.desktop_mode else None,
                    )
                    account = await store.get_account(account_id)
                else:
                    account = await store.create_account(
                        email=email,
                        region=region,
                        display_name=display_name,
                        api_token=client.tokens.get("api_token"),
                        api_token_expiry=client.tokens.get("expiry"),
                        refresh_token=client.tokens.get("refresh"),
                        status="active",
                        user_id=user["id"],
                        # Desktop installs keep the Owlet login locally so a dead refresh
                        # token (e.g. after weeks powered off) never strands collection.
                        owlet_password=password if settings.desktop_mode else None,
                    )
                account_id = int(account["id"])
                if start_poller and not is_remote_mode():
                    # Exactly one poller per account: stop any already running for
                    # this account (e.g. started on boot) before attaching the new client.
                    await _stop_account_pollers(account_id)
                    live = state.setdefault("pollers", [])  # type: ignore[union-attr]
                    # Already connected above; the connect callback lets the
                    # poller rediscover socks later (a failing or new sock).
                    poller = build_account_poller(
                        store,
                        client,
                        account_id,
                        int(account.get("poll_interval_seconds") or settings.poll_interval_seconds),
                        connected=True,
                    )
                    poller.start()
                    live.append(poller)
                    state.setdefault("clients", []).append(client)  # type: ignore[union-attr]
                    client = None
            return account
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Could not validate Owlet account") from exc
        finally:
            if client is not None:
                await client.close()

    @app.post("/api/accounts")
    async def create_account(
        payload: dict[str, object] = JSON_BODY, user: dict = Depends(require_user)
    ):
        account = await _link_owlet_account(payload, user)
        return {"account": _public_account(account)}

    async def _clear_silence_if_idle(user_id: int) -> None:
        remaining = await store.list_accounts(user_id=user_id)
        if not any(a.get("status") != "disconnected" for a in remaining):
            ALERTS.clear_user_silence(user_id)

    @app.delete("/api/accounts/{account_id}")
    async def unlink_account(
        account_id: int = Path(ge=1), user: dict = Depends(require_user)
    ):
        """Unlink an Owlet account: stop its collector and delete it with all
        of its stored history. Irreversible — the UI gates it behind a
        typed confirmation."""
        async with account_lock:
            await _scope(user, account_id)  # 404s unless the user owns it
            await _stop_account_pollers(account_id)
            deleted = await store.delete_account(account_id, user_id=user["id"])
            if not deleted:
                raise HTTPException(status_code=404, detail="Not found")
            await _clear_silence_if_idle(int(user["id"]))
        return {"ok": True}

    @app.post("/api/accounts/{account_id}/disconnect")
    async def disconnect_account(
        account_id: int = Path(ge=1), user: dict = Depends(require_user)
    ):
        """Log an Owlet account out: stop its collector and clear the stored
        login, but keep all collected history. Non-destructive — re-linking the
        same login reactivates this account with its data intact."""
        async with account_lock:
            await _scope(user, account_id)  # 404s unless the user owns it
            await _stop_account_pollers(account_id)
            updated = await store.disconnect_account(account_id, user_id=user["id"])
            if not updated:
                raise HTTPException(status_code=404, detail="Not found")
            await _clear_silence_if_idle(int(user["id"]))
        return {"ok": True}

    @app.post("/onboarding/link")
    async def onboarding_link(
        email: str = Form(),
        password: str = Form(),
        region: str = Form(default="world"),
        user: dict = Depends(require_user),
    ):
        try:
            await _link_owlet_account({"email": email, "password": password, "region": region}, user)
        except HTTPException as exc:
            if exc.status_code == 429:
                raise
            return HTMLResponse(
                auth_pages.onboarding_page(
                    error="Owlet rejected that login - check email/password/region",
                    desktop_mode=settings.desktop_mode,
                ),
                status_code=400,
            )
        return RedirectResponse("/", status_code=303)

    @app.get("/api/devices")
    async def devices(
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        return {"devices": await store.list_devices(account_ids=await _scope(user, account))}

    @app.get("/share/{token}/api/devices")
    async def shared_devices(token: str = Path(min_length=20)):
        _require_share_token(token, settings)
        ids = await _share_scope()
        return {"devices": await store.list_devices(account_ids=ids)}

    @app.get("/api/device-info")
    async def device_info(
        account: int | None = Query(default=None, ge=1),
        device: str | None = Query(default=None),
        user: dict = Depends(require_user),
    ):
        """Static device facts from the latest snapshot: firmware, hardware,
        radio MACs — the once-per-change copy of the Ayla payload."""
        snapshot = await store.get_device_snapshot(
            account_ids=await _scope(user, account), device_serial=device
        )
        if snapshot is None:
            return {"info": None}
        payload = snapshot["payload"]

        def prop(name: str) -> object | None:
            value = payload.get(name)
            return value.get("value") if isinstance(value, dict) else value

        def config(field: str) -> object | None:
            raw_cfg = prop("CONFIG_STATUS")
            if isinstance(raw_cfg, str):
                try:
                    return json.loads(raw_cfg).get(field)
                except ValueError:
                    return None
            if isinstance(raw_cfg, dict):
                return raw_cfg.get(field)
            return None

        return {
            "info": {
                "device_serial": snapshot["device_serial"],
                "captured_at": snapshot["updated_at"],
                "sock_firmware": prop("oem_sock_version"),
                "base_firmware": prop("oem_base_version"),
                "flash_firmware": prop("oem_flash_version"),
                "hardware_version": prop("hardware_version"),
                "sock_mac": config("smac"),
                "base_mac": config("bmac"),
            }
        }

    @app.get("/api/readings")
    async def readings(
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        limit: int = Query(default=5000, ge=1, le=100_000),
        include_raw: bool = Query(default=False),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        ids = await _scope(user, account)
        rows = (
            await store.get_readings(hours=hours, limit=limit, device_serial=device, account_ids=ids)
            if include_raw
            else await store.get_analysis_readings(hours=hours, limit=limit, device_serial=device, account_ids=ids)
        )
        return [_reading_response(row, include_raw=include_raw) for row in rows]

    @app.get("/share/{token}/api/readings")
    async def shared_readings(
        token: str = Path(min_length=20),
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        limit: int = Query(default=5000, ge=1, le=100_000),
        device: str | None = Query(default=None),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        rows = await store.get_analysis_readings(
            hours=hours, limit=limit, device_serial=device, account_ids=ids
        )
        return [_reading_response(row) for row in rows]

    @app.get("/api/summary")
    async def summary(
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        return await store.get_summary(
            hours=hours, device_serial=device, account_ids=await _scope(user, account)
        )

    @app.get("/share/{token}/api/summary")
    async def shared_summary(
        token: str = Path(min_length=20),
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        device: str | None = Query(default=None),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        return await store.get_summary(hours=hours, device_serial=device, account_ids=ids)

    @app.get("/api/insights")
    async def insights(
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        ids = await _scope(user, account)
        rows = await store.get_analysis_readings(hours=hours, limit=100_000, device_serial=device, account_ids=ids)
        rows = await store.exclude_challenge_readings(rows, account_ids=ids)
        cap = await _duration_cap_for(ids)
        return await asyncio.to_thread(build_insights, rows, max_gap_seconds=cap)

    @app.get("/share/{token}/api/insights")
    async def shared_insights(
        token: str = Path(min_length=20),
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        device: str | None = Query(default=None),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        rows = await store.get_analysis_readings(
            hours=hours, limit=100_000, device_serial=device, account_ids=ids
        )
        rows = await store.exclude_challenge_readings(rows, account_ids=ids)
        cap = await _duration_cap_for(ids)
        return await asyncio.to_thread(build_insights, rows, max_gap_seconds=cap)

    async def _duration_cap_for(ids: list[int] | None) -> int:
        """Longest interval one reading may be credited for in this scope.

        Uses each poller's live interval, else the stored account interval,
        else the configured default. A multi-account scope takes the slowest
        account's cap: a documented approximation, generous only to the
        faster accounts and never zeroing the slow one's intervals."""
        wanted = None if ids is None else set(ids)
        intervals = [
            int(interval)
            for p in state.get("pollers", [])  # type: ignore[union-attr]
            if (wanted is None or getattr(p, "account_id", None) in wanted)
            and isinstance((interval := getattr(p, "interval_seconds", None)), int)
            and interval > 0
        ]
        if not intervals:
            try:
                accounts = await store.list_accounts()
            except Exception:
                logger.exception("Could not read poll intervals; using the default cap")
                accounts = []
            intervals = [
                int(interval)
                for a in accounts
                if (wanted is None or int(a["id"]) in wanted)
                and isinstance((interval := a.get("poll_interval_seconds")), int)
                and interval > 0
            ]
        return duration_cap(max(intervals, default=settings.poll_interval_seconds))

    async def _o2_thresholds_for(user: dict, ids: list[int]) -> tuple[int, int]:
        """The account's oxygen tiers, so rollup counters match what the pages
        paint. Falls back to the shipped defaults when nothing is configured."""
        accounts = await store.list_accounts(user_id=user["id"])
        scoped = set(ids)
        prefs = next(
            (a.get("dashboard_preferences") for a in accounts if int(a["id"]) in scoped),
            None,
        )
        return resolve_o2_thresholds(prefs)

    @app.get("/api/rollups")
    async def rollups(
        bucket: Literal["5m", "15m", "30m", "hour", "6h", "12h", "day"] = Query(default="hour"),
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        ids = await _scope(user, account)
        o2_warn, o2_critical = await _o2_thresholds_for(user, ids)
        # History is immutable; only the newest bucket moves. A short server-side
        # cache turns repeat loads (every page needs rollups) into instant hits.
        # Thresholds are part of the key so retuning them re-counts immediately.
        cap = await _duration_cap_for(ids)
        key = (tuple(ids), bucket, hours, device, o2_warn, o2_critical, cap)
        cached = rollup_cache.get(key)
        now_monotonic = time.monotonic()
        if cached and now_monotonic - cached[0] < 45:
            payload = cached[1]
        else:
            # 300k covers a gapless 14-day window at the 5s poll cadence — the
            # Rhythms pages ask for 336h and must not lose their oldest days.
            rows = await store.get_analysis_readings(
                hours=hours, limit=300_000, device_serial=device, account_ids=ids
            )
            rows = await store.exclude_challenge_readings(rows, account_ids=ids)
            payload = {
                "bucket": bucket,
                "rollups": await asyncio.to_thread(
                    build_rollups,
                    rows,
                    bucket=bucket,
                    o2_warn=o2_warn,
                    o2_critical=o2_critical,
                    max_gap_seconds=cap,
                ),
            }
            rollup_cache[key] = (now_monotonic, payload)
            while len(rollup_cache) > 64:
                rollup_cache.pop(next(iter(rollup_cache)))
        return JSONResponse(payload, headers={"Cache-Control": "private, max-age=30"})

    @app.get("/share/{token}/api/rollups")
    async def shared_rollups(
        token: str = Path(min_length=20),
        bucket: Literal["5m", "15m", "30m", "hour", "6h", "12h", "day"] = Query(default="hour"),
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        device: str | None = Query(default=None),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        rows = await store.get_analysis_readings(
            hours=hours, limit=300_000, device_serial=device, account_ids=ids
        )
        rows = await store.exclude_challenge_readings(rows, account_ids=ids)
        return {
            "bucket": bucket,
            "rollups": await asyncio.to_thread(
                build_rollups, rows, bucket=bucket, max_gap_seconds=await _duration_cap_for(ids)
            ),
        }


    @app.get("/api/notifications")
    async def notifications(
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        return await store.get_notifications(
            hours=hours,
            limit=limit,
            offset=offset,
            device_serial=device,
            account_ids=await _scope(user, account),
        )

    @app.get("/share/{token}/api/notifications")
    async def shared_notifications(
        token: str = Path(min_length=20),
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        device: str | None = Query(default=None),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        return await store.get_notifications(
            hours=hours, limit=limit, offset=offset, device_serial=device, account_ids=ids
        )

    @app.get("/api/oxygen-challenges")
    async def oxygen_challenges(
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        return await store.get_oxygen_challenges(
            hours=hours,
            limit=limit,
            offset=offset,
            device_serial=device,
            account_ids=await _scope(user, account),
        )

    @app.get("/share/{token}/api/oxygen-challenges")
    async def shared_oxygen_challenges(
        token: str = Path(min_length=20),
        hours: int | None = Query(default=None, ge=1, le=24 * 365),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        device: str | None = Query(default=None),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        return await store.get_oxygen_challenges(
            hours=hours, limit=limit, offset=offset, device_serial=device, account_ids=ids
        )

    @app.post("/api/oxygen-challenges")
    async def create_oxygen_challenge(
        payload: dict[str, object] = JSON_BODY,
        user: dict = Depends(require_user),
    ):
        start_time = payload.get("start_time")
        start = _challenge_time(start_time, "start_time")
        end_time = payload.get("end_time")
        end: datetime | None = None
        if isinstance(end_time, str) and end_time:
            end = _challenge_time(end_time, "end_time")
            if end < start:
                raise HTTPException(status_code=400, detail="end_time must not be before start_time")
        account_id = payload.get("account_id")
        requested = (
            int(account_id)
            if isinstance(account_id, int | str) and str(account_id).isdigit()
            else None
        )
        ids = await _scope(user, requested)
        if not ids:
            raise HTTPException(status_code=400, detail="Link an Owlet account first")
        target_account_id = ids[0]
        return await store.create_oxygen_challenge(
            start_time=start,
            end_time=end,
            label=str(payload.get("label") or "Oxygen challenge")[:120],
            notes=str(payload.get("notes") or "")[:2000],
            account_id=target_account_id,
        )

    @app.get("/api/oxygen-challenges/{challenge_id}")
    async def oxygen_challenge(
        challenge_id: int = Path(ge=1),
        user: dict = Depends(require_user),
    ):
        try:
            return await store.get_oxygen_challenge(
                challenge_id, account_ids=await _scope(user, None)
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Challenge not found") from exc

    @app.get("/share/{token}/api/oxygen-challenges/{challenge_id}")
    async def shared_oxygen_challenge(
        token: str = Path(min_length=20),
        challenge_id: int = Path(ge=1),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        try:
            return await store.get_oxygen_challenge(challenge_id, account_ids=ids)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Challenge not found") from exc

    @app.patch("/api/oxygen-challenges/{challenge_id}")
    async def update_oxygen_challenge(
        challenge_id: int = Path(ge=1),
        payload: dict[str, object] = JSON_BODY,
        user: dict = Depends(require_user),
    ):
        start_value = payload.get("start_time")
        end_value = payload.get("end_time")
        start_time = start_value if isinstance(start_value, str) else None
        end_time = end_value if isinstance(end_value, str) else None
        clear_end_time = "end_time" in payload and not end_time
        try:
            current = await store.get_oxygen_challenge(  # ownership check -> KeyError
                challenge_id, account_ids=await _scope(user, None)
            )
            eff_start = _challenge_time(start_time or current["start_time"], "start_time")
            eff_end = None
            if not clear_end_time:
                effective_end_time = end_time or current.get("end_time")
                if effective_end_time:
                    eff_end = _challenge_time(effective_end_time, "end_time")
            if eff_end is not None and eff_end < eff_start:
                raise HTTPException(status_code=400, detail="end_time must not be before start_time")
            return await store.update_oxygen_challenge(
                challenge_id,
                start_time=eff_start if start_time else None,
                end_time=eff_end if end_time else None,
                label=str(payload["label"])[:120] if "label" in payload else None,
                notes=str(payload["notes"])[:2000] if "notes" in payload else None,
                clear_end_time=clear_end_time,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Challenge not found") from exc

    @app.delete("/api/oxygen-challenges/{challenge_id}")
    async def delete_oxygen_challenge(
        challenge_id: int = Path(ge=1),
        user: dict = Depends(require_user),
    ):
        deleted = await store.delete_oxygen_challenge(
            challenge_id, account_ids=await _scope(user, None)
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="Challenge not found")
        return {"ok": True}

    @app.get("/api/readings/window")
    async def readings_window(
        around: str = Query(min_length=10),
        span: int = Query(default=45, ge=5, le=24 * 60),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        """A precise slice around a moment — feeds the focus modal without
        dragging the whole history over the wire."""
        try:
            center = datetime.fromisoformat(around.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid timestamp") from exc
        if center.tzinfo is None:
            center = center.replace(tzinfo=UTC)
        half = timedelta(minutes=span / 2)
        rows = await store.get_readings_window(
            start=center - half,
            end=center + half,
            device_serial=device,
            account_ids=await _scope(user, account),
        )
        return [_reading_response(row) for row in rows]

    @app.post("/api/notifications/read")
    async def mark_notifications_read(user: dict = Depends(require_user)):
        marked = await store.mark_notifications_read(account_ids=await _scope(user, None))
        return {"ok": True, "marked": marked}

    @app.get("/api/events")
    async def care_events(
        hours: int | None = Query(default=48, ge=1, le=24 * 365),
        limit: int = Query(default=500, ge=1, le=2000),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        events = await store.get_care_events(
            hours=hours, limit=limit, account_ids=await _scope(user, account)
        )
        return {"events": events}

    @app.post("/api/events")
    async def create_care_event(
        payload: dict[str, object] = JSON_BODY,
        user: dict = Depends(require_user),
    ):
        kind = str(payload.get("kind") or "").strip()
        if not kind or len(kind) > 60:
            raise HTTPException(status_code=400, detail="kind is required (max 60 chars)")
        at = payload.get("at")
        note = str(payload.get("note") or "")[:500]
        method = str(payload.get("method") or "").strip()
        if method not in ("", "bottle", "nursing", "solids"):
            method = ""
        amount_ml = payload.get("amount_ml")
        amount_ml = (
            round(float(amount_ml), 1)
            if isinstance(amount_ml, (int, float)) and 0 < float(amount_ml) <= 500
            else None
        )
        duration_min = payload.get("duration_min")
        duration_min = (
            round(float(duration_min), 1)
            if isinstance(duration_min, (int, float)) and 0 < float(duration_min) <= 180
            else None
        )
        account_id = payload.get("account_id")
        requested = (
            int(account_id)
            if isinstance(account_id, int | str) and str(account_id).isdigit()
            else None
        )
        ids = await _scope(user, requested)
        if not ids:
            raise HTTPException(status_code=400, detail="Link an Owlet account first")
        try:
            event = await store.create_care_event(
                account_id=ids[0],
                at=at if isinstance(at, str) and at else datetime.now(UTC),
                kind=kind,
                note=note,
                method=method,
                amount_ml=amount_ml,
                duration_min=duration_min,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid timestamp") from exc
        return {"event": event}

    @app.delete("/api/events/{event_id}")
    async def delete_care_event(
        event_id: int = Path(ge=1),
        user: dict = Depends(require_user),
    ):
        deleted = await store.delete_care_event(event_id, account_ids=await _scope(user, None))
        if not deleted:
            raise HTTPException(status_code=404, detail="Event not found")
        return {"ok": True}

    @app.get("/api/widget")
    async def widget(
        hours: int = Query(default=24, ge=1, le=24 * 30),
        device: str | None = Query(default=None),
        account: int | None = Query(default=None, ge=1),
        user: dict = Depends(require_user),
    ):
        ids = await _scope(user, account)
        return await _widget_payload(
            store, hours=hours, device=device, account_ids=ids,
            max_gap_seconds=await _duration_cap_for(ids),
        )

    async def _snooze_seconds_for(user: dict, ids: list[int]) -> int:
        """The shortest configured snooze among the user's accounts in scope
        (unset counts as the default). Any read error falls back to the default."""
        try:
            scoped = set(ids)
            accounts = await store.list_accounts(user_id=user["id"])
            values = [
                resolve_alert_timing(a.get("dashboard_preferences"))[0]
                for a in accounts
                if int(a["id"]) in scoped
            ]
            return min(values, default=SNOOZE_SECONDS)
        except Exception:
            logger.exception("Could not read snooze preference; using default")
            return SNOOZE_SECONDS

    def _collector_summary(ids: list[int]) -> tuple[bool, str]:
        """(collecting, collector_status) for the caller's own accounts only."""
        wanted = set(ids)
        mine = [
            p
            for p in state.get("pollers", [])  # type: ignore[union-attr]
            if getattr(p, "account_id", None) in wanted
        ]
        if not mine:
            return False, "none"
        statuses = {
            "retrying"
            if (getattr(p, "_task", None) is not None and p._task.done())
            else getattr(p, "status", "ok")
            for p in mine
        }  # test fakes have no status
        for worst in ("needs_signin", "retrying", "starting"):
            if worst in statuses:
                return True, worst
        return True, "ok"

    def _recording_fault(ids: list[int]) -> bool:
        wanted = set(ids)
        return any(
            bool(getattr(p, "recording_fault", False))
            for p in state.get("pollers", [])  # type: ignore[union-attr]
            if getattr(p, "account_id", None) in wanted
        )

    async def _poll_interval_seconds(user: dict, ids: list[int]) -> int | None:
        wanted = set(ids)
        poller_intervals = [
            int(interval)
            for p in state.get("pollers", [])  # type: ignore[union-attr]
            if getattr(p, "account_id", None) in wanted
            and isinstance((interval := getattr(p, "interval_seconds", None)), int)
            and interval > 0
        ]
        if poller_intervals:
            return max(poller_intervals)
        accounts = await store.list_accounts(user_id=user["id"])
        account_intervals = [
            int(interval)
            for a in accounts
            if int(a["id"]) in wanted
            and isinstance((interval := a.get("poll_interval_seconds")), int)
            and interval > 0
        ]
        return max(account_intervals, default=None)

    @app.get("/api/alert-state")
    async def alert_state(user: dict = Depends(require_user)):
        ids = await _scope(user, None)
        collecting, collector_status = _collector_summary(ids)
        payload = ALERTS.state(
            user["id"], ids, collecting, monotonic_now(),
            remote_mode=is_remote_mode(),
            snooze_seconds=await _snooze_seconds_for(user, ids),
        )
        payload["collector_status"] = collector_status
        payload["recording_fault"] = _recording_fault(ids)
        payload["poll_interval_seconds"] = await _poll_interval_seconds(user, ids)
        return payload

    # Sleep timer on the expanded widget: how far back a run may reach, and the
    # longest gap between readings that still counts as one unbroken run (a
    # longer silence, e.g. the sock off with no rows stored, ends it).
    WIDGET_SLEEP_LOOKBACK = timedelta(hours=16)
    WIDGET_SLEEP_MAX_GAP = timedelta(minutes=10)

    def _sleep_kind(value: object) -> str | None:
        """Map a stored sleep_state to "asleep" (ASLEEP_STATES, the awake
        chime's set), "awake" (AWAKE_STATE) or None (0, null, anything else)."""
        if value is None:
            return None
        text = str(value).strip()
        try:
            number = float(text)
            if math.isfinite(number) and number == int(number):
                text = str(int(number))  # "8.0" -> "8"
        except ValueError:
            pass
        if text in ASLEEP_STATES:
            return "asleep"
        if text == AWAKE_STATE:
            return "awake"
        return None

    def _as_utc(value: datetime | str) -> datetime:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else value
        return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment

    def _account_interval(account_id: int, account: dict | None = None) -> int:
        """One account's poll interval: its live poller, else the stored
        setting, else the configured default."""
        for p in state.get("pollers", []):  # type: ignore[union-attr]
            interval = getattr(p, "interval_seconds", None)
            if getattr(p, "account_id", None) == account_id and isinstance(interval, int) and interval > 0:
                return interval
        stored = (account or {}).get("poll_interval_seconds")
        if isinstance(stored, int) and stored > 0:
            return stored
        return int(settings.poll_interval_seconds)

    async def _widget_sleep(
        account_id: int, serial: str, stale_seconds: int, now: datetime,
        *, interval_seconds: int | None = None,
    ) -> dict | None:
        """{"state": "asleep"|"awake", "since": iso} for one device, or None.

        Read-only: only SELECTs readings; never calls the alert engine.
        None when there is no reading, the newest one is older than the stale
        timeout, the sock is off or charging, or the state is unknown. "since"
        is the earliest reading of the current run of that state, where a
        different state, a sock-off/disconnected/frozen/charging row or a gap
        longer than WIDGET_SLEEP_MAX_GAP (or the cadence's duration cap, if
        longer) ends the run, bounded to WIDGET_SLEEP_LOOKBACK."""
        latest = await store.get_latest_device_reading(account_id=account_id, device_serial=serial)
        if latest is None:
            return None
        newest = _as_utc(latest.recorded_at)
        if (now - newest).total_seconds() > stale_seconds:
            return None
        if latest.charging or is_offline_reading(latest):
            return None
        kind = _sleep_kind(latest.sleep_state)
        if kind is None:
            return None

        max_gap = max(WIDGET_SLEEP_MAX_GAP, timedelta(seconds=duration_cap(interval_seconds)))
        bound = now - WIDGET_SLEEP_LOOKBACK
        start = prev = newest
        # One gap's worth past the bound, so a run that reaches beyond it is
        # recognised and reported as starting at the bound.
        rows = await store.get_sleep_state_history(
            account_id=account_id, device_serial=serial, since=bound - max_gap
        )
        for recorded_at, sleep_state, charging, hr, spo2, flagged in rows:  # newest first
            moment = _as_utc(recorded_at)
            if moment > newest:
                continue
            offline = (
                flagged
                or charging
                or (hr is not None and hr <= 0)
                or (spo2 is not None and spo2 <= 0)
            )
            if offline or _sleep_kind(sleep_state) != kind or prev - moment > max_gap:
                break
            start = prev = moment
        since = max(start, bound)
        return {
            "state": kind,
            "since": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    @app.get("/api/widget-series")
    async def widget_series(
        minutes: int = Query(default=10),
        user: dict = Depends(require_user),
    ):
        minutes = max(1, min(60, minutes))
        ids = await _scope(user, None)
        accounts = {int(a["id"]): a for a in await store.list_accounts(user_id=user["id"])}

        # Read-only: same call /api/alert-state makes on every poll.
        alert = ALERTS.state(
            user["id"], ids, _collector_summary(ids)[0], monotonic_now(),
            remote_mode=is_remote_mode(),
            snooze_seconds=await _snooze_seconds_for(user, ids),
        )
        chosen: tuple[int, str] | None = None
        for wanted in ("red", "amber"):
            for dev in alert["devices"]:
                if (
                    dev.get("level") == wanted
                    and dev.get("device_serial") != "TEST"
                    and int(dev.get("account_id") or 0) in accounts
                ):
                    chosen = (int(dev["account_id"]), str(dev["device_serial"]))
                    break
            if chosen:
                break
        if chosen is None:
            chosen = await store.latest_reading_device(ids)
        if chosen is None:
            warn, critical = resolve_o2_thresholds(None)
            return {
                "device_serial": None,
                "warn_threshold": warn,
                "critical_threshold": critical,
                "points": [],
                "sleep": None,
            }

        account_id, serial = chosen
        prefs = accounts[account_id].get("dashboard_preferences")
        warn, critical = resolve_o2_thresholds(prefs)
        since = datetime.now(UTC) - timedelta(minutes=minutes)
        rows = await store.get_spo2_series(
            account_id=account_id, device_serial=serial, since=since, limit=60 * 60
        )
        points = []
        for recorded_at, spo2 in rows:
            try:
                moment = datetime.fromisoformat(recorded_at)
            except ValueError:
                continue
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            points.append(
                {
                    "t": moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "spo2": int(round(spo2)),
                }
            )
        try:
            interval = _account_interval(account_id, accounts[account_id])
            sleep = await _widget_sleep(
                account_id, serial, effective_stale_after(prefs, interval), datetime.now(UTC),
                interval_seconds=interval,
            )
        except Exception:
            logger.exception("Could not compute the widget sleep timer; sending none")
            sleep = None
        return {
            "device_serial": serial,
            "warn_threshold": warn,
            "critical_threshold": critical,
            "points": points,
            "sleep": sleep,
        }

    @app.post("/api/alert/snooze")
    async def alert_snooze(user: dict = Depends(require_user)):
        ids = await _scope(user, None)
        secs = await _snooze_seconds_for(user, ids)
        until = ALERTS.snooze(user["id"], ids, monotonic_now(), snooze_seconds=secs)
        return {
            "snoozed_until": alert_iso(until),
            "snooze_seconds": secs,
        }

    @app.post("/api/alert/acknowledge")
    async def alert_acknowledge(user: dict = Depends(require_user)):
        ids = await _scope(user, None)
        until = ALERTS.acknowledge(user["id"], ids, monotonic_now())
        return {"acknowledged_until": alert_iso(until)}

    @app.post("/api/alert/test")
    async def alert_test(body: AlertTestBody, user: dict = Depends(require_user)):
        now = monotonic_now()
        ALERTS.set_test(user["id"], body.level, body.seconds, now)
        ids = await _scope(user, None)
        collecting, collector_status = _collector_summary(ids)
        payload = ALERTS.state(
            user["id"], ids, collecting, now,
            remote_mode=is_remote_mode(),
            snooze_seconds=await _snooze_seconds_for(user, ids),
        )
        payload["collector_status"] = collector_status
        payload["recording_fault"] = _recording_fault(ids)
        payload["poll_interval_seconds"] = await _poll_interval_seconds(user, ids)
        return payload

    @app.get("/widget")
    async def widget_window(user: dict = Depends(require_user)):
        return HTMLResponse(widget_page.render())

    @app.get("/share/{token}/api/widget")
    async def shared_widget(
        token: str = Path(min_length=20),
        hours: int = Query(default=24, ge=1, le=24 * 30),
        device: str | None = Query(default=None),
    ):
        _require_share_token(token, settings)
        ids = await _share_scope()
        return await _widget_payload(
            store, hours=hours, device=device, account_ids=ids,
            max_gap_seconds=await _duration_cap_for(ids),
        )

    return app


async def _widget_payload(
    store: ReadingStore,
    hours: int = 24,
    device: str | None = None,
    account_ids: list[int] | None = None,
    max_gap_seconds: int | None = None,
) -> dict[str, object]:
    readings = await store.get_analysis_readings(hours=hours, limit=100_000, device_serial=device, account_ids=account_ids)
    summary = await store.get_summary(hours=hours, device_serial=device, account_ids=account_ids)
    insights = build_insights(
        await store.exclude_challenge_readings(readings, account_ids=account_ids),
        max_gap_seconds=max_gap_seconds or duration_cap(None),
    )
    # Fixed week-wide window: the unread badge and toast source must not
    # shrink with the caller's vitals window (the shell polls with hours=1).
    notifications = await store.get_notifications(
        hours=24 * 7,
        limit=1,
        offset=0,
        device_serial=device,
        account_ids=account_ids,
    )
    latest_reading = readings[-1].model_dump(mode="json", exclude={"raw"}) if readings else {}
    latest = latest_reading or insights.get("latest") or {}
    breathing = insights.get("breathing") or {}
    latest_notification = notifications["items"][0] if notifications["items"] else None
    return {
        "updated_at": latest.get("recorded_at") if isinstance(latest, dict) else None,
        "sock_reporting": bool(readings) and not is_offline_reading(readings[-1]),
        "window": summary["window"],
        "oxygen_now": latest.get("oxygen_saturation") if isinstance(latest, dict) else None,
        "oxygen_avg": summary["oxygen_saturation"]["avg"],
        "heart_rate": latest.get("heart_rate") if isinstance(latest, dict) else None,
        "trend": breathing.get("direction"),
        "trend_sentence": breathing.get("plain_language"),
        "battery": latest.get("battery") if isinstance(latest, dict) else None,
        "battery_minutes": latest.get("battery_minutes") if isinstance(latest, dict) else None,
        "charging": bool(latest.get("charging")) if isinstance(latest, dict) else False,
        "signal_strength": latest.get("signal_strength") if isinstance(latest, dict) else None,
        "notification_count": notifications["total"],
        "unread_notifications": notifications.get("unread_total", 0),
        "latest_notification": latest_notification,
    }


def _public_dashboard_preferences_patch(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    allowed: dict[str, object] = {}
    chart_visibility = value.get("chart_visibility")
    if isinstance(chart_visibility, dict):
        allowed["chart_visibility"] = {
            str(key): bool(setting)
            for key, setting in chart_visibility.items()
            if str(key) in {"heartRate", "oxygen", "movement", "skinTemperature", "notifications", "o2Trailing30", "o2Baseline4h", "o2TrendSignal"}
            and isinstance(setting, bool)
        }
    chart_settings = value.get("chart_settings")
    if isinstance(chart_settings, dict):
        safe_settings: dict[str, object] = {}
        window_value = chart_settings.get("window")
        if str(window_value) in {"6", "12", "24", "72", "168", "720", "all"}:
            safe_settings["window"] = str(window_value)
        smoothing = chart_settings.get("smoothing")
        if str(smoothing) in {"raw", "5", "15", "30", "60", "240"}:
            safe_settings["smoothing"] = str(smoothing)
        layout_value = chart_settings.get("layout")
        if str(layout_value) in {"combined", "split"}:
            safe_settings["layout"] = str(layout_value)
        for key in ("challenge_bands", "sleep_highlight", "sleep_ballpark"):
            if isinstance(chart_settings.get(key), bool):
                safe_settings[key] = bool(chart_settings[key])
        allowed["chart_settings"] = safe_settings
    theme_value = value.get("theme")
    if str(theme_value) in {"auto", "light", "dark"}:
        allowed["theme"] = str(theme_value)
    if str(value.get("movement_source")) in {"raw", "bucket"}:
        allowed["movement_source"] = str(value.get("movement_source"))
    if str(value.get("o2_display")) in {"raw", "smoothed"}:
        allowed["o2_display"] = str(value.get("o2_display"))
    if isinstance(value.get("feed_tracking"), bool):
        allowed["feed_tracking"] = bool(value.get("feed_tracking"))
    baby_name = value.get("baby_name")
    if isinstance(baby_name, str):
        allowed["baby_name"] = baby_name.strip()[:40]
    if "birth_date" in value:
        raw_birth = value.get("birth_date")
        if raw_birth in (None, ""):
            allowed["birth_date"] = None
        else:
            birth = _valid_birth_date(raw_birth)
            if birth is not None:
                allowed["birth_date"] = birth
    if "o2_alert_threshold" in value:
        raw_threshold = value.get("o2_alert_threshold")
        if raw_threshold in (None, 0, "", "0"):
            allowed["o2_alert_threshold"] = None
        elif _finite_number(raw_threshold) and 80 <= int(raw_threshold) <= 95:
            allowed["o2_alert_threshold"] = int(raw_threshold)
    # Two-tier oxygen colouring. Each bound is validated on its own; the
    # ordering rule (critical strictly below warn) is applied when the pair is
    # resolved, so saving one half of the pair can never wedge the other.
    for key in ("o2_warn_threshold", "o2_critical_threshold"):
        if key in value:
            raw_bound = value.get(key)
            if raw_bound in (None, ""):
                allowed[key] = None
            elif (
                _finite_number(raw_bound)
                and O2_THRESHOLD_MIN <= int(raw_bound) <= O2_THRESHOLD_MAX
            ):
                allowed[key] = int(raw_bound)
    for key, default, low, high in (
        ("alert_snooze_seconds", SNOOZE_SECONDS, SNOOZE_MIN_SECONDS, SNOOZE_MAX_SECONDS),
        ("alert_stale_seconds", STALE_SECONDS, STALE_MIN_SECONDS, STALE_MAX_SECONDS),
    ):
        if key in value:
            raw_seconds = value.get(key)
            if raw_seconds in (None, "") and not isinstance(raw_seconds, bool):
                allowed[key] = None
            elif (
                isinstance(raw_seconds, (int, float))
                and not isinstance(raw_seconds, bool)
                and math.isfinite(raw_seconds)
            ):
                allowed[key] = clamp_setting_seconds(raw_seconds, default, low, high)
    if isinstance(value.get("awake_chime"), bool):
        allowed["awake_chime"] = bool(value.get("awake_chime"))
    for key in ("night_start", "night_end"):
        if key in value:
            clock = _valid_clock(value.get(key))
            if clock is not None:
                allowed[key] = clock
    if "readiness_report_time" in value:
        raw_time = value.get("readiness_report_time")
        if raw_time in (None, ""):
            allowed["readiness_report_time"] = None
        else:
            clock = _valid_clock(raw_time)
            if clock is not None:
                allowed["readiness_report_time"] = clock
    if "tz_offset_minutes" in value:
        raw_offset = value.get("tz_offset_minutes")
        if _finite_number(raw_offset) and -840 <= int(raw_offset) <= 840:
            allowed["tz_offset_minutes"] = int(raw_offset)
    if "timezone" in value:
        raw_tz = value.get("timezone")
        if raw_tz in (None, "", "auto"):
            allowed["timezone"] = None
        elif isinstance(raw_tz, str) and len(raw_tz) <= 64:
            try:
                ZoneInfo(raw_tz)
            except (KeyError, ValueError, ZoneInfoNotFoundError):
                pass
            else:
                allowed["timezone"] = raw_tz
    return allowed


def _valid_clock(value: object) -> str | None:
    """Accept 'HH:MM' 24-hour strings and nothing else."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return None
    try:
        hour, minute = int(value[:2]), int(value[3:])
    except ValueError:
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return None


def _valid_birth_date(value: object) -> str | None:
    """Accept an ISO 'YYYY-MM-DD' date that isn't in the future or absurdly old."""
    if not isinstance(value, str):
        return None
    try:
        birth = date.fromisoformat(value)
    except ValueError:
        return None
    today = datetime.now(UTC).date()
    if birth > today or birth < today - timedelta(days=366 * 6):
        return None
    return birth.isoformat()


def _public_account(account: dict[str, object]) -> dict[str, object]:
    return {
        "id": account.get("id"),
        "email": account.get("email"),
        "region": account.get("region"),
        "display_name": account.get("display_name"),
        "status": account.get("status"),
        "poll_interval_seconds": account.get("poll_interval_seconds"),
        "dashboard_preferences": account.get("dashboard_preferences") if isinstance(account.get("dashboard_preferences"), dict) else {},
        "last_validated_at": account.get("last_validated_at"),
        "created_at": account.get("created_at"),
        "updated_at": account.get("updated_at"),
        "has_refresh_token": bool(account.get("refresh_token")),
        "has_api_token": bool(account.get("api_token")),
    }


def _require_share_token(token: str, settings: Settings) -> None:
    expected = valid_share_token(settings.owlet_share_token)
    if not expected or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=404)


def _share_path_is_authorized(path: str, token: str | None) -> bool:
    expected = valid_share_token(token)
    if not expected or not path.startswith("/share/"):
        return False
    candidate = path.removeprefix("/share/").split("/", 1)[0]
    return bool(candidate) and secrets.compare_digest(candidate, expected)


app = create_app()
