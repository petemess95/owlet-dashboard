"""Source checks for polling contracts not covered by the browser tests."""
from __future__ import annotations

from pathlib import Path

PAGES = Path(__file__).resolve().parent.parent / "app" / "static" / "pages"
NOW = (PAGES / "now.js").read_text(encoding="utf-8")
NIGHT = (PAGES / "night.js").read_text(encoding="utf-8")
SHELL = (PAGES / "shell.js").read_text(encoding="utf-8")
RUNTIME = (PAGES / "runtime.js").read_text(encoding="utf-8")


def test_focus_modal_uses_the_configured_warn_threshold():
    assert "v < 90" not in NOW and "p.y < 90" not in NOW and "&lt;90<" not in NOW
    assert "values.filter(v => v < O2.warn)" in NOW
    assert "time &lt;${O2.warn}" in NOW
    assert "if (p.y < O2.warn) {" in NOW


def test_fetch_helpers_redirect_on_401():
    for page in (NOW, NIGHT, SHELL):
        src = page + RUNTIME
        assert "status === 401" in src and "location.assign('/login')" in src


def test_today_live_refresh_fetches_24_hours_of_widget_data():
    refresh = NOW[NOW.index("async function refresh()"):NOW.index("let refreshTimer")]
    assert "fetchJson(`/api/widget?hours=24" in refresh


def test_bell_fetches_one_week_of_notifications_with_a_25_item_limit():
    assert "/api/notifications?hours=168&limit=25" in SHELL
