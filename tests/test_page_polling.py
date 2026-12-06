"""Item 13: page polling fails safe and stays scoped.

The page scripts are static, unlinted files, so these are source checks;
behaviour is covered by the node narrative test and manual runs.
"""
from __future__ import annotations

import re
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


def test_fetch_helpers_reject_errors_and_redirect_on_401():
    for page in (NOW, NIGHT, SHELL):
        assert "window.owletRuntime" in page
        src = page + RUNTIME
        assert "status === 401" in src and "location.assign('/login')" in src
        assert "if (!res.ok)" in src or "if (!r.ok)" in src


def test_live_refreshes_use_the_checked_helpers():
    refresh = NOW[NOW.index("async function refresh()"):NOW.index("let refreshTimer")]
    assert "fetchJson(`/api/readings?hours=1" in refresh
    assert "fetchJson(`/api/widget?hours=24" in refresh
    assert "r.json()" not in refresh
    assert "fetchFailing = true" in refresh and "fetchFailing = false" in refresh
    assert "(tierState.stale || fetchFailing) ? '○ not live'" in NOW
    assert re.search(r"fetchJson\(`/api/rollups\?bucket=5m&hours=336[^`]*`\)\.catch", NIGHT)
    assert "fetchOk('/api/widget?hours=1' + shellScopeQuery())" in SHELL


def test_shell_uses_the_selected_account():
    assert "shellAccounts[0]" not in SHELL
    assert "fetchOk('/api/notifications?hours=168&limit=25' + shellScopeQuery())" in SHELL
