"""Item 20: page copy names the baby, or says "your baby"/"their", never assumes "she"."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent / "app"
PAGES = [
    *sorted((APP / "static" / "pages").glob("*.js")),
    *sorted((APP / "static").glob("*.js")),
    *sorted(APP.glob("*_page*.py")),
    APP / "shell.py",
    APP / "dashboard.py",
]
GENDERED = re.compile(r"\b(?:she|her|hers|herself)\b", re.IGNORECASE)


@pytest.mark.parametrize("path", PAGES, ids=lambda p: p.name)
def test_page_copy_has_no_gendered_pronouns(path):
    hits = [
        f"{n}: {line.strip()}"
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if GENDERED.search(line)
    ]
    assert not hits, hits


def test_rhythms_falls_back_to_your_baby():
    src = (APP / "static" / "pages" / "rhythms.js").read_text(encoding="utf-8")
    assert "const baby = () => BABY ? esc(BABY) : 'your baby';" in src
    assert "BABY = deviceName;" in src
