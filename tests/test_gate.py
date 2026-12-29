"""The gated listener (ui/gate.py): a second door for one web server on the
local network, which signs people in before it forwards to this page. Every
address, name and secret here is made up."""

from __future__ import annotations

import asyncio
import http.client
import os
import socket
import subprocess
import sys
import time

import pytest

from helpers import ROOT, free_port, request
from test_ui import play

pytest.importorskip("fastapi")

UI = os.path.join(ROOT, "ui")
if UI not in sys.path:
    sys.path.insert(0, UI)

import core  # noqa: E402
import gate  # noqa: E402
import server  # noqa: E402

SECRET = "made-up-secret-" + "x" * 40
NAME = "jobs.example.com"
PEER = "192.0.2.10"
CONFIG = gate.Config(bind="127.0.0.1", port=8765, peer=PEER, host=NAME, secret=SECRET.encode())
GOOD = [("host", NAME), ("x-app-gate", SECRET)]
ORIGIN = ("origin", f"https://{NAME}")


def ask(path, method="GET", headers=GOOD, peer=PEER, app=None):
    """One request as the gated listener hands it over: status, headers, body."""
    return request(app or gate.Gate(server.app, CONFIG), path, method, headers, peer=peer)


def without(name):
    return [h for h in GOOD if h[0] != name]


BAD = {
    "wrong sender": dict(peer="192.0.2.7"),
    "this machine as sender": dict(peer="127.0.0.1"),
    "no secret": dict(headers=without("x-app-gate") + [ORIGIN]),
    "wrong secret": dict(headers=without("x-app-gate") + [("x-app-gate", SECRET[:-1] + "y"), ORIGIN]),
    "two secrets": dict(headers=GOOD + [("x-app-gate", SECRET), ORIGIN]),
    "no host": dict(headers=without("host") + [ORIGIN]),
    "loopback host": dict(headers=without("host") + [("host", "127.0.0.1:8765"), ORIGIN]),
    "host with port": dict(headers=without("host") + [("host", NAME + ":443"), ORIGIN]),
    "another host": dict(headers=without("host") + [("host", "files.example.com"), ORIGIN]),
    "two hosts": dict(headers=GOOD + [("host", "evil.example.net"), ORIGIN]),
    "unrelated site": dict(headers=GOOD + [("origin", "https://evil.example.net")]),
    "sibling site": dict(headers=GOOD + [("origin", "https://files.example.com")]),
    "plain http origin": dict(headers=GOOD + [("origin", f"http://{NAME}")]),
    "null origin": dict(headers=GOOD + [("origin", "null")]),
    "two origins": dict(headers=GOOD + [ORIGIN, ("origin", "https://evil.example.net")]),
}


@pytest.mark.parametrize("case", BAD)
def test_everything_else_gets_a_short_403(case):
    status, _, body = ask("/api/health", **{"headers": GOOD + [ORIGIN], **BAD[case]})
    assert (status, body) == (403, b"Forbidden")


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_a_change_needs_the_origin(method):
    assert ask("/api/usage/check", method)[::2] == (403, b"Forbidden")


def test_the_right_request_is_answered_and_kept_nowhere():
    for headers in (GOOD, GOOD + [ORIGIN]):
        status, head, _ = ask("/api/health", headers=headers)
        assert status == 200
        assert head["cache-control"] == "no-store"
    assert ask("/app.js")[1]["cache-control"] == "no-store"


def test_the_secret_is_not_passed_on():
    seen = []

    async def inner(scope, receive, send):
        seen.extend(scope["headers"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    assert ask("/", headers=GOOD + [("cookie", "a=b")], app=gate.Gate(inner, CONFIG))[0] == 200
    assert seen == [(b"host", NAME.encode()), (b"cookie", b"a=b")]
    assert SECRET not in repr(CONFIG)


def _routes():
    for route in server.app.routes:
        path = route.path
        for part in ("{date}", "{n}", "{company:path}", "{name}", "{rel:path}", "{run_id}"):
            path = path.replace(part, "1")
        assert "{" not in path, f"name the new part of {route.path} here"
        for method in route.methods:
            yield path, method


def test_every_route_is_behind_the_one_check():
    routes = list(_routes())
    assert len(routes) > 30
    for path, method in routes:
        origin = [] if method in ("GET", "HEAD") else [ORIGIN]
        for case in (dict(peer="192.0.2.7"), dict(headers=without("x-app-gate") + origin),
                     dict(headers=GOOD + [("origin", "https://evil.example.net")])):
            status = ask(path, method, **{"headers": GOOD + origin, **case})[0]
            assert status == 403, (method, path, case)


def test_a_redirect_through_the_gate_stays_on_https():
    status, head, _ = ask("/api/health/")
    assert status == 307 and head["location"] == f"https://{NAME}/api/health"


def test_no_websocket():
    sent = []

    async def inner(scope, receive, send):
        raise AssertionError("reached the page")

    async def run():
        async def send(message):
            sent.append(message)
        await gate.Gate(inner, CONFIG)({"type": "websocket"}, None, send)

    asyncio.run(run())
    assert sent == [{"type": "websocket.close", "code": 1008}]


@pytest.mark.parametrize("path", ["/api/quit", "/api/restart", "/api/quit/", "/api/restart/",
                                  "/api/quit\n", "/api/restart\n", "/api/quit\n/"])   # %0A in the address
def test_no_quit_or_restart_through_the_gate(path, monkeypatch):
    monkeypatch.setattr(core, "restart", lambda *a: pytest.fail("restarted"))
    monkeypatch.setattr(server, "SERVER", object())
    assert ask(path, "POST", GOOD + [ORIGIN])[::2] == (403, b"Forbidden")


def test_a_wrong_address_shows_its_page_through_the_gate_alone():
    here = GOOD + [("accept", "text/html")]
    status, head, page = ask("/nothing", headers=here)
    assert status == 404 and head["cache-control"] == "no-store" and b"There is no page at this address" in page
    assert ask("/nothing", headers=here, peer="192.0.2.7")[::2] == (403, b"Forbidden")


def test_the_page_offers_no_restart_through_the_gate(monkeypatch):
    monkeypatch.setattr(core, "launcher", lambda: "launch.sh")
    assert b'"restart":false' in ask("/api/health")[2]


def test_no_service_worker_through_the_gate():
    assert ask("/sw.js")[0] == 404
    status, _, page = ask("/")
    assert status == 200 and b"<html data-gated " in page
    assert b'href="manifest.webmanifest' in page and b'crossorigin="use-credentials"' in page
    # Without the gate's mark the page and its worker are as they were.
    plain = server.page_html()
    assert "data-gated" not in plain and "crossorigin" not in plain


GATED_STORY = """
const slow = () => wait(150).then(() => ({ ok: true }));   // 30 s: the page's own waits run 200 times as fast
const tried = async html => {
  const page = open("jobs.example.com", "#digests", { "/api/health": { started: 1 }, "PUT /slow": slow }, {}, html);
  await wait();
  return [page.run("CAN_COPY"), await page.run('api("/slow", { method: "PUT" }).then(() => "done", e => e.message)')];
};
seen.gated = await tried(PAGE);
seen.phone = await tried(PAGE.replace("data-gated", "data-other"));
"""


def test_the_page_through_the_gate_keeps_no_copy_and_cuts_no_change_off():
    """What app.js does with the gate's mark: no copy on the device, and a change
    is not cut off after the phone's 12 s, since an update takes longer."""
    page = ask("/")[2].decode()
    assert "<html data-gated " in page
    # The stand-in page reads only attributes with a value.
    seen = play(GATED_STORY, page.replace("<html data-gated ", '<html data-gated="" '))
    assert seen["gated"] == [False, "done"]
    assert seen["phone"][0] is True and "cannot be saved" in seen["phone"][1]


def test_the_loopback_page_is_as_before():
    here = [("host", "127.0.0.1:8765")]
    local = dict(peer="127.0.0.1", app=server.app)
    status, head, body = ask("/sw.js", headers=here, **local)
    assert status == 200 and head["cache-control"] == "no-cache"
    assert ask("/", headers=here, **local)[2] == server.page_html().encode()
    # The secret opens nothing there: only a request addressed to this machine.
    assert ask("/api/health", headers=GOOD, **local)[0] == 403
    assert ask("/api/health", headers=here + [("x-forwarded-for", "192.0.2.1")], **local)[0] == 403


# --------------------------------------------------------------- configuration

@pytest.fixture
def secret_file(tmp_path):
    path = tmp_path / "secret"
    path.write_text(SECRET + "\n")
    path.chmod(0o600)
    return path


def env(secret_file, **more):
    return {"BS_GATE_BIND": "127.0.0.1", "BS_GATE_PEER": PEER, "BS_GATE_HOST": NAME,
            "BS_GATE_SECRET_FILE": str(secret_file), **more}


def test_nothing_configured_means_no_gate():
    assert gate.from_env({"HOME": "/nowhere", "BS_LAUNCHD": "1"}, 8765) is None


def test_the_configuration(secret_file):
    got = gate.from_env(env(secret_file), 8765)
    assert got == CONFIG
    assert gate.from_env(env(secret_file, BS_GATE_PORT="9000"), 8765).port == 9000


def test_the_secrets_default_place(tmp_path, secret_file):
    folder = tmp_path / ".config" / "app-gate"
    folder.mkdir(parents=True)
    secret_file.rename(folder / "secret")
    settings = env("", HOME=str(tmp_path))
    del settings["BS_GATE_SECRET_FILE"]
    assert gate.from_env(settings, 8765).secret == SECRET.encode()


@pytest.mark.parametrize("change", [
    {"BS_GATE_BIND": ""}, {"BS_GATE_PEER": ""}, {"BS_GATE_HOST": ""},
    {"BS_GATE_BIND": "0.0.0.0"}, {"BS_GATE_BIND": "::"}, {"BS_GATE_BIND": "localhost"},
    {"BS_GATE_PEER": "proxy"}, {"BS_GATE_HOST": "https://jobs.example.com"},
    {"BS_GATE_PORT": "http"}, {"BS_GATE_PORT": "0"},
])
def test_a_configuration_that_is_wrong_is_refused(secret_file, change):
    with pytest.raises(ValueError, match=next(iter(change))):
        gate.from_env(env(secret_file, **change), 8765)


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o606])
def test_a_secret_others_can_read_is_refused(secret_file, mode):
    secret_file.chmod(mode)
    with pytest.raises(ValueError, match="chmod 600") as err:
        gate.from_env(env(secret_file), 8765)
    assert SECRET not in str(err.value)


@pytest.mark.parametrize("text", ["", "   \n", "s" * 31, "é" * 40, "two words " * 5])
def test_a_secret_that_is_empty_short_or_odd_is_refused(secret_file, text):
    secret_file.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="secret") as err:
        gate.from_env(env(secret_file), 8765)
    assert not text.strip() or text.strip() not in str(err.value)


def test_a_missing_secret_is_refused(tmp_path):
    for path in (tmp_path / "none", tmp_path):
        with pytest.raises(ValueError, match="secret"):
            gate.from_env(env(path), 8765)


# ------------------------------------------------------------ a real listener

def get(port, path, headers, source=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5,
                                      source_address=(source, 0) if source else None)
    try:
        conn.request("GET", path, headers=dict(headers))
        r = conn.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        conn.close()


def turned_away(port, source="127.0.0.1"):
    """What a sender hears that connects and has said nothing yet, up to the
    listener closing."""
    for _ in range(300):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=5,
                                          source_address=(source, 0)) as s:
                return b"".join(iter(lambda: s.recv(4096), b""))
        except ConnectionRefusedError:
            time.sleep(0.05)
    pytest.fail(f"nothing answered on {port}")


def waited_for(port, path, headers, seconds=15):
    for _ in range(int(seconds / 0.05)):
        try:
            return get(port, path, headers)
        except OSError:
            time.sleep(0.05)
    pytest.fail(f"nothing answered on {port}")


@pytest.fixture
def listener():
    started = []

    def start(peer="127.0.0.1", port=None):
        port = port or free_port()
        config = gate.Config("127.0.0.1", port, peer, NAME, SECRET.encode())
        started.append(gate.Listener(server.app, config, grace=1))
        return port

    yield start
    for one in started:
        one.stop()


def test_a_forwarded_address_changes_nothing(listener):
    port = listener(peer="192.0.2.7")
    lied = GOOD + [("x-forwarded-for", "192.0.2.7")]
    # Turned away as it connects, so it holds no file handle.
    answer = turned_away(port)
    assert answer.startswith(b"HTTP/1.1 403 Forbidden\r\n") and answer.endswith(b"\r\n\r\nForbidden")
    port = listener()
    assert waited_for(port, "/api/health", lied)[0] == 200
    assert turned_away(port, "127.0.0.2").startswith(b"HTTP/1.1 403 ")
    status, head, _ = get(port, "/api/health", [("host", NAME)])
    assert status == 403 and "server" not in head


def test_a_runs_stream_comes_through(listener, monkeypatch):
    class Run:
        status = "done"

        def follow(self, start, beat):
            yield (0, "a line")
            yield None

    monkeypatch.setattr(server.runs, "get", lambda run_id: Run())
    port = listener()
    status, head, body = waited_for(port, "/api/runs/1/stream?start=0", GOOD)
    assert status == 200 and head["content-type"].startswith("text/event-stream")
    assert head["cache-control"] == "no-store" and "content-length" not in head
    assert body == b"id: 0\ndata: a line\n\nevent: done\ndata: done\n\n"


def test_an_address_not_up_yet_is_tried_again(listener, monkeypatch, capsys):
    monkeypatch.setattr(gate, "RETRY", 0.05)
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = listener(port=taken.getsockname()[1])
        time.sleep(0.3)
    assert waited_for(port, "/api/health", GOOD)[0] == 200
    assert capsys.readouterr().out.count("cannot listen") == 1


def test_the_gate_never_takes_the_pages_own_port(secret_file, monkeypatch, capsys):
    for name, value in env(secret_file).items():     # bound to 127.0.0.1
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(gate, "Listener", lambda *a: "opened")
    assert server.open_gate(8765) is None
    assert "gated listener is off" in capsys.readouterr().out
    monkeypatch.setenv("BS_GATE_PORT", "9000")
    assert server.open_gate(8765) == "opened"


# ------------------------------------------------------------- the whole page

@pytest.mark.skipif(os.name != "posix", reason="file modes")
@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_the_page_starts_with_the_gate_or_without(secret_file, monkeypatch, capsys, mode):
    secret_file.chmod(mode)
    port, gated = free_port(), free_port()
    settings = {k: v for k, v in os.environ.items() if not k.startswith("BS_")}
    gate_settings = env(secret_file, BS_GATE_PEER="127.0.0.1", BS_GATE_PORT=str(gated))
    if mode != 0o600:                   # open_gate() is how main() opens the gate
        for name in set(os.environ) - set(settings):
            monkeypatch.delenv(name)
        for name, value in gate_settings.items():
            monkeypatch.setenv(name, value)
        assert server.open_gate(port) is None
        printed = capsys.readouterr().out
        assert "gated listener is off" in printed and SECRET not in printed
        return
    settings.update(gate_settings)
    proc = subprocess.Popen([sys.executable, "-u", os.path.join(UI, "server.py"),
                             "--port", str(port), "--no-open"], env=settings,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        here = [("host", f"127.0.0.1:{port}")]
        assert waited_for(port, "/api/health", here)[0] == 200
        assert waited_for(gated, "/api/health", GOOD)[0] == 200
    finally:
        proc.terminate()
        printed = proc.communicate(timeout=15)[0]
    assert SECRET not in printed
    assert "gated listener is off" not in printed, printed
