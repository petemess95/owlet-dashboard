from __future__ import annotations

from datetime import UTC, datetime


def parse_time(value: str | datetime) -> datetime:
    """Parse a timestamp into an aware UTC datetime, treating naive values as UTC."""
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
