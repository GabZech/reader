from __future__ import annotations

from conftest import wait_for_js
from test_service_worker_browser import _live_server

# On an iPhone the installed app's window could end up displaced: the page
# scrolled, or the visual viewport shifted 50pt, while the bars were drawn
# where they always are. The phone's Diagnostics showed `vv=762+50`, then no
# tap on Close or the bottom bar reached anything until the app was left and
# reopened; scrolling still worked. The page puts itself back at the top-left
# whenever it finds itself displaced, unless a field is focused (the keyboard
# moves things on purpose) or the page is zoomed in.

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"></head><body>
<div style="height: 3000px">tall</div>
<input id="field">
<script src="/static/app.js"></script>
</body></html>"""

# What the phone does, as far as a test can: the visual viewport says it is
# 50 down, and scrolling to the top-left puts it right (a hit is recorded).
DISPLACE = """() => {
  window.__shift = 50;
  window.__scale = 1;
  window.__calls = [];
  window.__log = [];
  window.readerLog = (event, detail) => window.__log.push([event, detail]);
  const view = window.visualViewport;
  Object.defineProperty(view, "offsetTop", { configurable: true, get: () => window.__shift });
  Object.defineProperty(view, "scale", { configurable: true, get: () => window.__scale });
  window.scrollTo = (x, y) => {
    window.__calls.push([x, y]);
    window.__shift = 0;
  };
}"""

SIGNAL = "() => window.visualViewport.dispatchEvent(new Event('scroll'))"


def _open(phone, origin):
    phone.route(
        f"{origin}/guard",
        lambda route: route.fulfill(content_type="text/html", body=PAGE),
    )
    phone.goto(f"{origin}/guard")
    phone.wait_for_load_state("load")


def test_a_page_scrolled_away_from_the_top_goes_back(phone, monkeypatch, tmp_path):
    with _live_server(monkeypatch, tmp_path) as (origin, _server):
        _open(phone, origin)
        phone.evaluate("() => window.scrollTo(0, 60)")
        wait_for_js(phone, "window.scrollY === 0")


def test_a_shifted_viewport_is_put_back_and_noted(phone, monkeypatch, tmp_path):
    with _live_server(monkeypatch, tmp_path) as (origin, _server):
        _open(phone, origin)
        phone.evaluate(DISPLACE)
        phone.evaluate(SIGNAL)

        assert phone.evaluate("() => window.__calls") == [[0, 0]]
        wait_for_js(phone, "window.__log.length >= 2")
        events = phone.evaluate("() => window.__log")
        assert events[0][0] == "viewport-reset"
        assert "offset=50" in events[0][1]
        assert events[1][0] == "viewport-after"
        assert "offset=0" in events[1][1]


def test_the_keyboard_and_zoom_are_left_alone(phone, monkeypatch, tmp_path):
    with _live_server(monkeypatch, tmp_path) as (origin, _server):
        _open(phone, origin)
        phone.evaluate(DISPLACE)

        # A field has focus: the keyboard moves the page on purpose.
        phone.focus("#field")
        phone.evaluate(SIGNAL)
        assert phone.evaluate("() => window.__calls") == []

        # Zoomed in: the visual viewport pans on purpose.
        phone.evaluate("() => { document.activeElement.blur(); window.__scale = 2; }")
        phone.evaluate(SIGNAL)
        assert phone.evaluate("() => window.__calls") == []

        # Neither: the guard is awake, so the two checks above mean something.
        phone.evaluate("() => { window.__scale = 1; }")
        phone.evaluate(SIGNAL)
        assert phone.evaluate("() => window.__calls") == [[0, 0]]
