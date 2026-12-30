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
          constructor(url) { this.url = url; if (url.includes("/api/stream")) window.stream = this; }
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


def test_terminal_stays_usable_after_a_restart_and_ignores_late_output(page):
    status(page)
    page.locator("[data-panel=terminal]").click()
    page.evaluate("""() => {
        window.replies = [];
        window.runs = [];
        const request = window.fetch;
        window.fetch = (url, opts) => {
          if (!url.endsWith("/run")) return request(url, opts);
          runs.push(opts.headers["X-Cicvm-Run"]);
          return new Promise(resolve => replies.push(output => resolve(Response.json({output, status: 0}))));
        };
    }""")
    prompt = page.locator("#prompt input")
    prompt.fill("echo old")
    prompt.press("Enter")
    assert prompt.is_hidden()
    status(page, "second")
    assert prompt.is_visible()
    prompt.fill("echo new")
    prompt.press("Enter")
    page.evaluate("replies[0]('late reply')")
    assert prompt.is_hidden()
    page.evaluate("replies[1]('current reply')")
    prompt.wait_for(state="visible")
    assert page.evaluate("runs") == ["first", "second"]
    text = page.locator("#output").text_content()
    assert "current reply" in text and "late reply" not in text
    assert "Previous VM connection ended" in text


def test_queued_wheel_motion_preserves_direction_keys_and_steps_above_the_api_limit(page):
    status(page)
    page.evaluate("""
        window.inputs = [];
        const request = window.fetch;
        window.fetch = (url, opts) => {
          if (!url.endsWith("/input")) return request(url, opts);
          inputs.push(JSON.parse(opts.body));
          return Promise.resolve(new Response("{}"));
        };
        const turn = deltaY => document.querySelector("#screen").dispatchEvent(new WheelEvent("wheel", {deltaY}));
        document.querySelector("[data-key=menu]").click();
        for (let i = 0; i < 215; i++) turn(1);
        for (let i = 0; i < 4; i++) turn(-1);
        document.querySelector("[data-key=push]").click();
        turn(-1);
        document.querySelector("[data-key=option]").click();
    """)
    page.wait_for_function("() => inputs.at(-1)?.key === 'option'")
    assert page.evaluate("inputs") == [
        {"key": "menu"}, {"turn": 200}, {"turn": 15}, {"turn": -4},
        {"key": "push"}, {"turn": -1}, {"key": "option"}]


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


def test_log_bursts_have_a_bounded_history_and_no_hidden_rows(page):
    status(page)
    page.evaluate("""() => deliver({type: "log", text: "x\\n".repeat(150000) + "last "})""")
    page.evaluate("() => deliver({type: 'log', text: 'line\\n'})")
    assert page.locator("#log p").count() == 0
    page.locator("[data-panel=log]").click()
    page.wait_for_function("() => document.querySelector('#log').childElementCount === 5000")
    assert page.locator("#log p").last.text_content() == "last line"
    page.locator("#filter").fill("LAST")
    page.wait_for_function("() => document.querySelector('#log').childElementCount === 1")
    page.evaluate("""() => deliver({type: "log", text: "replacement\\n".repeat(5000)})""")
    page.wait_for_function("() => document.querySelector('#log').childElementCount === 0")
    page.evaluate("() => deliver({type: 'log', text: 'last warning\\n'})")
    assert page.locator("#log p.warning").text_content() == "last warning"


def test_activity_can_be_hidden_and_unchanged_status_keeps_the_rows(page):
    assert page.evaluate("new URL(stream.url).searchParams.get('compact')") == "true"
    event = {"id": 1, "command": "cicvm up", "time": 0, "agent": "alex", "state": "done", "ms": 10}
    status(page, activity=[event])
    assert page.locator("#activity tbody tr").count() == 0
    page.locator("[data-panel=activity]").click()
    assert page.locator("#activity tbody td").nth(2).text_content() == "cicvm up"
    page.evaluate("window.row = document.querySelector('#activity tbody tr')")
    page.evaluate("() => deliver({type: 'status', vms: []})")
    assert page.evaluate("row === document.querySelector('#activity tbody tr')")
    status(page, activity=[event])
    assert page.evaluate("row === document.querySelector('#activity tbody tr')")
    status(page, activity=[event | {"ms": 505, "state": "failed", "detail": "no VM"}])
    assert page.locator("#activity tbody small").text_content() == "no VM"
    status(page, activity=[])
    assert page.locator("#activity tbody tr").count() == 0
