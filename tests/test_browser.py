"""Exercise the actual page with deterministic VM events. No service or firmware needed."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from cicvm.paths import PACKAGE

playwright = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as pw:
        edge = Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft/Edge/Application/msedge.exe"
        if edge.is_file():
            instance = pw.chromium.launch(channel="msedge")
        else:
            instance = pw.chromium.launch()
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture
def page(browser):
    files = {"/": "index.html", "/web/app.js": "app.js", "/web/style.css": "style.css"}
    errors = []
    tab = browser.new_page(viewport={"width": 1280, "height": 800})
    tab.on("pageerror", lambda error: errors.append(str(error)))

    def serve(route):
        path = urlsplit(route.request.url).path
        if path in files:
            route.fulfill(path=PACKAGE / "web" / files[path])
        elif path == "/api/vms/default/snapshots":
            route.fulfill(json={})
        else:
            route.abort()

    tab.route("**/*", serve)
    tab.add_init_script("""
        window.WebSocket = class {
          constructor(url) { if (url.includes("/api/stream")) window.stream = this; }
          close() {}
        };
        window.deliver = data => window.stream.onmessage({data: JSON.stringify(data)});
    """)
    try:
        tab.goto("http://127.0.0.1:7785/")
        tab.wait_for_function("() => !!window.stream?.onmessage")
        yield tab
    finally:
        tab.close()
    assert not errors


def status(page, run="first", *, trip=None, paused=False, activity=None):
    vm = {"name": "default", "state": "ready", "run_id": run, "paused": paused,
          "cores": 0.1, "memory": 512, "uptime": 45, "trip": trip or {"range": 500}}
    page.evaluate("window.deliver", {"type": "status", "vms": [vm], "activity": activity or []})


def test_car_is_a_passive_view_and_preserves_a_field_being_edited(page):
    requests = []
    page.route("**/car", lambda route: (requests.append(route.request), route.fulfill(json={})))
    status(page, paused=True)
    page.locator("#car-fold summary").click()
    speed = page.locator("#car input[name=speed]")
    speed.fill("72")
    status(page, trip={"speed": 42, "range": 129}, paused=True)
    assert speed.input_value() == "72"
    assert page.locator("#car input[name=range]").input_value() == "129"
    assert page.locator("#state").text_content() == "Paused"
    assert not requests


def test_delayed_key_and_queued_key_do_not_reach_a_replacement_vm(page):
    requests = []

    def hold_first(route):
        requests.append(route)
        if len(requests) > 1:
            route.fulfill(json={})

    page.route("**/input", hold_first)
    status(page)
    with page.expect_request("**/input"):
        page.locator("[data-key=menu]").click()
    page.locator("[data-key=back]").click()
    assert len(requests) == 1
    status(page, "second")
    with page.expect_request("**/input"):
        page.locator("[data-key=option]").click()
    requests[0].fulfill(status=409, json={"error": "VM restarted"})
    page.wait_for_function("() => !document.querySelector('#toast').matches(':popover-open')")
    assert [(r.request.post_data_json["key"], r.request.headers["x-cicvm-run"]) for r in requests] == [
        ("menu", "first"), ("option", "second")]


def test_slow_decoder_keeps_updating_and_never_draws_the_previous_run(page):
    status(page)
    page.evaluate("""
        window.drawn = [];
        window.finish = [];
        window.createImageBitmap = blob => new Promise(resolve => {
          finish.push(() => resolve({ id: blob.size, close() {} }));
        });
        document.querySelector("#screen canvas").getContext("2d").drawImage = image => drawn.push(image.id);
        window.frame = size => { stream.onmessage({data: new Blob([new Uint8Array(size)])}); };
        frame(1); frame(2); frame(3);
    """)
    assert page.evaluate("finish.length") == 1
    page.evaluate("finish.shift()()")
    assert page.evaluate("drawn") == [1]
    status(page, "second")
    page.evaluate("frame(4); finish.shift()()")
    assert page.evaluate("drawn") == [1]
    page.evaluate("finish.shift()()")
    assert page.evaluate("drawn") == [1, 4]
