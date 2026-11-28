from __future__ import annotations

import asyncio
import logging
from typing import Any

from pyowletapi.api import OwletAPI
from pyowletapi.sock import Sock

from app.models import OwletReading, normalize_reading

logger = logging.getLogger(__name__)
REQUEST_TIMEOUT_SECONDS = 20.0

# pyowletapi's sign-in failures, matched by class name so a renamed or missing
# exception class can never break this import.
AUTH_ERROR_NAMES = frozenset({
    "OwletAuthenticationError",
    "OwletEmailError",
    "OwletPasswordError",
    "OwletCredentialsError",
})
CREDENTIAL_ERROR_NAMES = frozenset({
    "OwletEmailError",
    "OwletPasswordError",
    "OwletCredentialsError",
})
TRANSIENT_AUTH_MARKERS = (
    "500", "502", "503", "504", "429",
    "too_many_attempts", "temporarily", "timeout", "timed out", "connection",
)


def is_auth_error(exc: BaseException) -> bool:
    """True when exc (or anything in its cause/context chain) is an Owlet sign-in failure."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in AUTH_ERROR_NAMES:
            return True
        current = current.__cause__ or current.__context__
    return False


def is_credential_error(exc: BaseException) -> bool:
    """True only when exc represents a likely credential rejection rather than a transient error."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        name = type(current).__name__
        if name in CREDENTIAL_ERROR_NAMES:
            return True
        if name == "OwletAuthenticationError":
            text = str(current).lower()
            return not any(marker in text for marker in TRANSIENT_AUTH_MARKERS)
        current = current.__cause__ or current.__context__
    return False


class OwletClient:
    """Small adapter around pyowletapi so the rest of the app stays testable."""

    def __init__(
        self,
        email: str | None = None,
        password: str | None = None,
        region: str = "world",
        *,
        api_token: str | None = None,
        api_token_expiry: float | None = None,
        refresh_token: str | None = None,
    ):
        self.email = email
        self.password = password
        self.region = region
        self.api = OwletAPI(
            region,
            user=email,
            password=password,
            token=api_token,
            expiry=api_token_expiry,
            refresh=refresh_token,
        )
        self.sock: Sock | None = None

    @property
    def tokens(self) -> dict[str, Any]:
        return dict(self.api.tokens)

    def discard_password(self) -> None:
        self.password = None
        if hasattr(self.api, "_password"):
            self.api._password = None  # noqa: SLF001 - pyowletapi has no public password-clear hook.

    async def connect(self) -> None:
        await asyncio.wait_for(self.api.authenticate(), timeout=REQUEST_TIMEOUT_SECONDS)
        devices_response = await asyncio.wait_for(
            self.api.get_devices(), timeout=REQUEST_TIMEOUT_SECONDS
        )
        devices = _unwrap_devices(devices_response)
        if not devices:
            raise RuntimeError("No Owlet devices found for this account")

        # Prefer Smart Sock / Dream Sock v3 devices, but fall back to first device.
        chosen = devices[0]
        for candidate in devices:
            device = candidate.get("device", candidate)
            model = str(device.get("oem_model") or device.get("model") or "").lower()
            if "ss3" in model or "sock" in model:
                chosen = candidate
                break

        device_data = chosen.get("device", chosen)
        self.sock = Sock(self.api, device_data)
        if len(devices) > 1:
            logger.warning(
                "Owlet account has %d devices; monitoring %s only", len(devices), self.sock.serial
            )
        logger.info("Connected to Owlet device serial=%s", self.sock.serial)

    async def reauthenticate(self, password: str) -> None:
        """Force a fresh password sign-in (e.g. when a refresh token expired)."""
        old_token = getattr(self.api, "_auth_token", None)
        old_refresh = getattr(self.api, "_refresh", None)
        old_expiry = getattr(self.api, "_expiry", None)
        headers = getattr(self.api, "headers", None)
        old_auth = headers.get("Authorization") if isinstance(headers, dict) else None
        self.password = password
        self.api._password = password  # noqa: SLF001
        self.api._auth_token = None  # noqa: SLF001
        self.api._refresh = None  # noqa: SLF001
        self.api._expiry = None  # noqa: SLF001
        if isinstance(headers, dict):
            headers.pop("Authorization", None)
        try:
            await self.connect()
        except BaseException:
            self.api._auth_token = old_token  # noqa: SLF001
            self.api._refresh = old_refresh  # noqa: SLF001
            self.api._expiry = old_expiry  # noqa: SLF001
            if isinstance(headers, dict) and old_auth is not None:
                headers["Authorization"] = old_auth
            raise
        finally:
            self.discard_password()

    async def read_once(self) -> OwletReading:
        if self.sock is None:
            await self.connect()
        assert self.sock is not None
        response: dict[str, Any] = await asyncio.wait_for(
            self.sock.update_properties(), timeout=REQUEST_TIMEOUT_SECONDS
        )
        properties = response.get("properties") or {}
        raw_properties = response.get("raw_properties") or {}
        merged = {**raw_properties, **properties}
        return normalize_reading(merged, device_serial=self.sock.serial)

    async def close(self) -> None:
        await self.api.close()


def _unwrap_devices(devices_response: Any) -> list[dict[str, Any]]:
    if isinstance(devices_response, list):
        return devices_response
    if isinstance(devices_response, dict):
        if isinstance(devices_response.get("response"), list):
            return devices_response["response"]
        if isinstance(devices_response.get("devices"), list):
            return devices_response["devices"]
    return []
