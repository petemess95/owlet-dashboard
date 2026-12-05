from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_SHARE_TOKENS = frozenset({"change-me-to-a-long-random-token"})


def valid_share_token(token: str | None) -> str | None:
    """Return a usable share token, or None when blank, too short, or a shipped placeholder."""
    if not isinstance(token, str):
        return None
    cleaned = token.strip()
    if len(cleaned) < 20 or cleaned.lower() in PLACEHOLDER_SHARE_TOKENS:
        return None
    return cleaned


class Settings(BaseSettings):
    owlet_email: str | None = Field(default=None, alias="OWLET_EMAIL")
    owlet_password: str | None = Field(default=None, alias="OWLET_PASSWORD")
    owlet_region: str = Field(default="world", alias="OWLET_REGION")
    # Owlet's own app refreshes roughly every 5 seconds; match that by default.
    poll_interval_seconds: int = Field(default=5, alias="POLL_INTERVAL_SECONDS")
    database_path: Path = Field(default=Path("data/owlet.sqlite3"), alias="DATABASE_PATH")
    host: str = Field(default="127.0.0.1", alias="HOST")
    port: int = Field(default=8788, alias="PORT")
    owlet_share_token: str | None = Field(default=None, alias="OWLET_SHARE_TOKEN")
    owlet_share_user_email: str | None = Field(default=None, alias="OWLET_SHARE_USER_EMAIL")
    # Off by default: only the first user can sign up (auth_routes._signup_open).
    allow_signup: bool = Field(default=False, alias="ALLOW_SIGNUP")
    # Seeds an 'admin'/'password' login at startup. Convenience for local/desktop
    # use only - NEVER enable on a publicly reachable deployment.
    seed_default_admin: bool = Field(default=False, alias="SEED_DEFAULT_ADMIN")
    # Set by the desktop shell: surfaces the collects-only-while-running warning.
    desktop_mode: bool = Field(default=False, alias="OWLET_DESKTOP")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    @property
    def has_owlet_credentials(self) -> bool:
        return bool(self.owlet_email and self.owlet_password)

    @property
    def share_enabled(self) -> bool:
        return valid_share_token(self.owlet_share_token) is not None
