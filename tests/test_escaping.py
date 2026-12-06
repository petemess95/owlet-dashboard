"""Item 12: server and user strings never reach the DOM as markup.

The page scripts are static files, so the client-side sites are checked by
source (each interpolation goes through the page's escape helper); the night
narrative is also exercised in node (tests/night_narrative.test.cjs).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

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
