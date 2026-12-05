from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from pyowletapi.api import OwletAPI
from pyowletapi.sock import Sock

from app.models import OwletReading, _to_bool, normalize_reading

logger = logging.getLogger(__name__)
REQUEST_TIMEOUT_SECONDS = 20.0

# pyowletapi flattens these with bool(value), so a raw string "0" becomes True.
# Re-derive them from the raw Ayla property whenever it is present.
_RAW_FLAG_SOURCES = (
    ("critical_oxygen_alert", "CRIT_OX_ALRT"),
    ("low_oxygen_alert", "LOW_OX_ALRT"),
    ("sock_off", "SOCK_OFF"),
    ("sock_disconnected", "SOCK_DISCON_ALRT"),
)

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
# An OwletAuthenticationError is a credential rejection only when its text says
# so. This is an allow-list: pyowletapi also raises OwletAuthenticationError for
# outages ("Generic ayla ... error, contact dev", "API failure 403, contact dev",
# "Too many incorrect attempts", HTML error pages), which must stay transient so
# a blip never marks an account as needing sign-in.
CREDENTIAL_AUTH_MARKERS = (
    "invalid login credentials",
    "refresh token not valid",
    "no refresh token supplied",
    "username or password not supplied",
    "invalid id token",
    "invalid mini token",
    "supplied region not valid",
)
RATE_LIMIT_AUTH_MARKERS = ("too many incorrect attempts", "too_many_attempts")


def _exception_chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def is_auth_error(exc: BaseException) -> bool:
    """True when exc (or anything in its cause/context chain) is an Owlet sign-in failure."""
    return any(type(e).__name__ in AUTH_ERROR_NAMES for e in _exception_chain(exc))


def is_credential_error(exc: BaseException) -> bool:
    """True only when Owlet rejected the credentials themselves (allow-list)."""
    for current in _exception_chain(exc):
        name = type(current).__name__
        if name in CREDENTIAL_ERROR_NAMES:
            return True
        if name == "OwletAuthenticationError":
            text = str(current).lower()
            if any(marker in text for marker in CREDENTIAL_AUTH_MARKERS):
                return True
    return False


def is_rate_limited(exc: BaseException) -> bool:
    """True when Owlet's sign-in is rate-limiting this account."""
    return any(
        type(e).__name__ in AUTH_ERROR_NAMES
        and any(marker in str(e).lower() for marker in RATE_LIMIT_AUTH_MARKERS)
        for e in _exception_chain(exc)
    )


@dataclass
class PollResult:
    """One poll across every sock on an account. ``failures`` maps a serial to
    the error reading it; ``expected`` is every sock discovery found."""

    readings: list[OwletReading] = field(default_factory=list)
    failures: dict[str, Exception] = field(default_factory=dict)
    expected: list[str] = field(default_factory=list)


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
        self.socks: list[Sock] = []

    @property
    def sock(self) -> Sock | None:
        return self.socks[0] if self.socks else None

    @sock.setter
    def sock(self, value: Sock | None) -> None:
        self.socks = [] if value is None else [value]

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

        sock_candidates = [c for c in devices if _is_sock_device(c.get("device", c))]
        if not sock_candidates:
            sock_candidates = [c for c in devices if not _is_non_sock_device(c.get("device", c))]
        if not sock_candidates:
            raise RuntimeError("No Owlet sock devices found for this account")

        self.socks = [Sock(self.api, c.get("device", c)) for c in sock_candidates]
        logger.info(
            "Connected to %d Owlet sock(s): %s",
            len(self.socks),
            ", ".join(s.serial for s in self.socks),
        )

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

    async def _read_sock(self, sock: Sock) -> OwletReading:
        response: dict[str, Any] = await asyncio.wait_for(
            sock.update_properties(), timeout=REQUEST_TIMEOUT_SECONDS
        )
        properties = response.get("properties") or {}
        raw_properties = response.get("raw_properties") or {}
        merged = {**raw_properties, **properties}
        for flag, raw_key in _RAW_FLAG_SOURCES:
            if raw_key in raw_properties:
                merged[flag] = _to_bool(raw_properties[raw_key])
        return normalize_reading(merged, device_serial=sock.serial)

    @property
    def serials(self) -> list[str]:
        return [str(s.serial) for s in self.socks]

    async def read_once(self) -> PollResult:
        """Read every sock. Raises only when all of them fail, so the
        whole-account failure path is unchanged; partial failures are reported
        per serial in the result."""
        if not self.socks:
            await self.connect()
        assert self.socks
        expected = self.serials
        if len(self.socks) == 1:
            return PollResult([await self._read_sock(self.socks[0])], {}, expected)
        result = PollResult(expected=expected)
        last_exc: Exception | None = None
        for sock in self.socks:
            try:
                result.readings.append(await self._read_sock(sock))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                result.failures[str(sock.serial)] = exc
                logger.warning("Failed reading Owlet sock serial=%s", sock.serial, exc_info=True)
        if not result.readings and last_exc is not None:
            raise last_exc
        return result

    async def close(self) -> None:
        await self.api.close()


def _device_text(device_data: dict[str, Any]) -> str:
    return " ".join(
        str(device_data.get(key) or "") for key in ("oem_model", "model", "product_name")
    ).lower()


def _is_sock_device(device_data: dict[str, Any]) -> bool:
    text = _device_text(device_data)
    return any(marker in text for marker in ("ss3", "ss2", "sock", "dream", "oss"))


def _is_non_sock_device(device_data: dict[str, Any]) -> bool:
    text = _device_text(device_data)
    return "cam" in text


def _unwrap_devices(devices_response: Any) -> list[dict[str, Any]]:
    if isinstance(devices_response, list):
        return devices_response
    if isinstance(devices_response, dict):
        if isinstance(devices_response.get("response"), list):
            return devices_response["response"]
        if isinstance(devices_response.get("devices"), list):
            return devices_response["devices"]
    return []
