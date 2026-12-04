"""Item 12: server and user strings never reach the DOM as markup.

The page scripts are static files, so the client-side sites are checked by
source (each interpolation goes through the page's escape helper); the night
narrative is also exercised in node (tests/night_narrative.test.cjs). The
desktop redirect page is rendered and inspected directly.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app import auth_pages
from app import main as main_module
from app.auth_store import AuthStore
from app.main import create_app
from app.store import ReadingStore
from tests.conftest import client_for
from tests.conftest import test_settings as _settings

PAGES = Path(__file__).resolve().parent.parent / "app" / "static" / "pages"


def _src(name: str) -> str:
    return (PAGES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ("shell.js", "escapeHtml(a.display_name || a.email)"),
        ("data.js", "${esc(label)}${esc(status)}</option>"),
        ("data.js", "${esc(item.label || 'Oxygen challenge')}"),
        ("data.js", "${esc(label)}</option>"),
        ("night.js", "<b>${esc(deviceName)}</b>"),
        ("rhythms.js", "esc(name) + '’s'"),
        ("rhythms.js", "<em>${esc(deviceName)}’s</em>"),
    ],
)
def test_user_strings_are_escaped_at_each_site(page, expected):
    assert expected in _src(page)


def test_no_raw_name_or_label_interpolation_left():
    raw = re.compile(
        r"\$\{(?:deviceName|name|label|item\.label|a\.display_name)\b[^}]*\}"
        r"|\+ \(a\.display_name"
    )
    for page in ("shell.js", "data.js", "night.js", "rhythms.js"):
        hits = [line for line in _src(page).splitlines() if "innerHTML" in line or "<option" in line]
        # The challenge summary's mini cards use constant labels.
        hits = [h for h in hits if 'class="mini"' not in h]
        assert not [h for h in hits if raw.search(h)], (page, [h for h in hits if raw.search(h)])


def test_escape_helpers_cover_markup_characters():
    for page in ("data.js", "night.js", "rhythms.js"):
        helper = next(line for line in _src(page).splitlines() if "const esc = " in line)
        for char, entity in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ('"', "&quot;")):
            assert char in helper and entity in helper, (page, char)


def _script_body(page: str) -> str:
    bodies = re.findall(r"<script>(.*?)</script>", page, re.S)
    return next(b for b in bodies if "location.replace" in b)


def test_desktop_redirect_script_is_json_not_html_escaped():
    page = auth_pages.desktop_redirect_page('https://x.example/?a=</script><b>&q="1"')
    body = _script_body(page)
    assert "&quot;" not in body and "&amp;" not in body
    assert "</script>" not in body and "</" not in body
    assert body.startswith('location.replace("https://x.example/?a=<\\/script>')
    # the visible text and meta refresh stay HTML-escaped
    assert "<b>" not in page.rsplit("</script>", 1)[1]


@pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/html,x", "//evil", "ftp://x", ""])
def test_desktop_redirect_rejects_non_http_urls(url):
    assert not auth_pages.is_http_url(url)
    with pytest.raises(ValueError):
        auth_pages.desktop_redirect_page(url)


def test_saved_non_http_backend_shows_the_launcher(tmp_path):
    store = ReadingStore(tmp_path / "owlet.sqlite3")
    settings = _settings(desktop_mode=True, database_path=str(tmp_path / "owlet.sqlite3"))
    app = create_app(store=store, settings=settings, start_poller=False, auth_store=AuthStore(store.db_path))
    main_module._write_desktop_config(settings, {"mode": "remote", "backend": "javascript:alert(1)"})
    with client_for(app) as client:
        home = client.get("/")
    assert home.status_code == 200
    assert "location.replace" not in home.text and "javascript:alert" not in home.text
    assert "How do you want to use this app?" in home.text
