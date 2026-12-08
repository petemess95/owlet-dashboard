"""Print the real HTML template for the requested browser test page."""

import sys

from app.night_page import render_night_page
from app.now_page import render_now_page
from app.rhythms_page import render_rhythms_page
from app.shell import render_shell
from app.widget_page import render as render_widget


def render_page(page: str) -> str:
    if page == "shell":
        return render_shell(view="now", title="Shell", body="")
    return {
        "today": render_now_page,
        "tonight": render_night_page,
        "rhythms": render_rhythms_page,
        "widget": render_widget,
    }[page]()


if __name__ == "__main__":
    sys.stdout.buffer.write(render_page(sys.argv[1]).encode("utf-8"))
