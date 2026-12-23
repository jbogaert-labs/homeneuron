"""The web server itself: sizes, slow requests, error pages and stopping."""

import http.client
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest
import uvicorn

from lokaleai import web
from lokaleai.main import _proxy_server, create_app
from tests.conftest import free_port, setup_admin

JSON = {"Content-Type": "application/json"}
FORM = {"Content-Type": "multipart/form-data; boundary=B"}
PART = b'--B\r\nContent-Disposition: form-data; name="file"; filename="x"\r\n\r\n'


@pytest.fixture
def served(settings):
    """The app behind a real server, as main() starts it."""
    app = create_app(settings, start_background=False)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, port=port, http=web.Protocol, server_header=False, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.02)
    yield port
    server.should_exit = True
    th.join(10)


def send(port, head, body=b"", wait=10.0):
    """Raw bytes to the server; the status line, or "" when it hangs up without an answer."""
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as s:
        s.sendall(head)
        try:
            s.sendall(body)
        except OSError:
            pass  # refused before everything was sent
        return s.recv(200).split(b"\r\n")[0].decode()


def post(path, length):
    head = (f"POST {path} HTTP/1.1", "Host: x", "X-LAI: 1", "Content-Type: application/json", f"Content-Length: {length}")
    return "\r\n".join((*head, "", "")).encode()


def test_large_bodies_are_refused(client):
    r = client.post("/api/auth/login", content=b"x" * 70_000, headers=JSON)
    assert (r.status_code, r.json()["detail"]) == (413, "request_too_large")
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["Cache-Control"] == "no-store"
    assert client.post("/api/crash/client", content=b"x" * (web.MB + 1), headers=JSON).status_code == 413
    # Without a length up front the counting happens on the way.
    r = client.post("/api/auth/login", content=(b"x" * 10_000 for _ in range(10)), headers=JSON)
    assert (r.status_code, r.json()["detail"]) == (413, "request_too_large")


def test_uploads_need_an_administrator_first(client, monkeypatch):
    seen = []
    monkeypatch.setattr("starlette.formparsers.MultiPartParser.parse", lambda self: seen.append(1))
    for path in ("/api/appearance/logo", "/api/plugins/install"):
        r = client.post(path, content=PART + b"x" * 1000 + b"\r\n--B--\r\n", headers=FORM)
        assert (r.status_code, r.json()["detail"]) == (401, "login_required")
    assert not seen


def test_upload_limits_leave_room_for_the_real_ones(admin):
    from lokaleai.appearance import MAX_BYTES
    from lokaleai.main import MAX_PLUGIN_ZIP

    limits = dict(web.UPLOADS)
    assert limits["/api/appearance/"] > max(MAX_BYTES.values()) + web.KB
    assert limits["/api/plugins/install"] > MAX_PLUGIN_ZIP + web.KB
    picture = b"\x89PNG\r\n\x1a\n" + b"x" * (3 * web.MB)
    assert admin.post("/api/appearance/background", files={"file": ("x", picture)}).status_code == 200


def test_refused_while_sending(served):
    assert " 413 " in send(served, post("/api/auth/login", 300 * web.MB), b"x" * web.MB)
    assert " 401 " in send(served, post("/api/plugins/install", 20 * web.MB), b"x" * web.MB)


def test_slow_requests_end(served, monkeypatch):
    monkeypatch.setattr(web, "HEAD_S", 0.5)
    monkeypatch.setattr(web, "CHUNK_S", 0.5)
    assert send(served, b"") == ""
    assert send(served, b"GET / HTTP/1.1\r\nHost: x\r\n") == ""
    assert " 408 " in send(served, post("/api/auth/login", 50), b"{")
    # A normal visitor on a kept connection is not cut off.
    c = http.client.HTTPConnection("127.0.0.1", served, timeout=5)
    for _ in range(4):
        c.request("GET", "/healthz")
        assert c.getresponse().read()
        time.sleep(0.3)


def test_long_answers_are_not_cut_off(settings, monkeypatch):
    """The time limits are for what comes in, not for work that takes long (loading a model)."""
    monkeypatch.setattr(web, "HEAD_S", 0.2)
    monkeypatch.setattr(web, "CHUNK_S", 0.2)

    async def app(scope, receive, send_):
        import asyncio

        await receive()
        gone = asyncio.create_task(receive())
        await asyncio.sleep(0.8)
        assert not gone.done()
        gone.cancel()
        await send_({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send_({"type": "http.response.body", "body": b"ok"})

    port = free_port()
    limited = web.RequestLimits(app, lambda path: {})
    server = uvicorn.Server(uvicorn.Config(limited, port=port, http=web.Protocol, lifespan="off", log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(0.02)
    assert httpx.post(f"http://127.0.0.1:{port}/api/x", json={}).text == "ok"
    server.should_exit = True
    th.join(10)


def test_errors_have_the_usual_headers_and_repeat_nothing(client):
    r = client.post("/api/auth/login", json={"username": "a", "password": {"x": "my-secret"}})
    assert r.status_code == 422 and "my-secret" not in r.text
    assert r.json()["detail"][0]["loc"] == ["body", "password"]
    for body in (b"1e999", b'{"username":NaN,"password":"x"}'):
        assert client.post("/api/auth/login", content=body, headers=JSON).status_code == 422

    @client.app.get("/api/boom")
    def boom():
        raise RuntimeError("boom")

    client.app.router.routes.insert(0, client.app.router.routes.pop())
    client._transport.raise_server_exceptions = False
    r = client.get("/api/boom")
    assert r.status_code == 500 and r.json()["detail"] == "internal_error"
    assert "default-src 'self'" in r.headers["Content-Security-Policy"] and r.headers["Cache-Control"] == "no-store"


def test_numbers_that_no_row_can_have(admin):
    assert admin.delete(f"/api/users/{10**30}").status_code == 422
    assert admin.delete("/api/users/999999").status_code == 404


def test_unknown_addresses(client):
    page = client.get("/nope")
    assert page.status_code == 404 and "text/html" in page.headers["Content-Type"]
    assert "does not exist" in page.text and "bestaat niet" in page.text
    api = client.get("/api/nope")
    assert (api.status_code, api.json()) == (404, {"detail": "not_found"})
    assert client.head("/healthz").status_code == 200


def test_host_names_for_the_metering_proxy(client, settings):
    for host in ("127.0.0.1:11435", "[::1]:11435", "localhost", "lokale-ai:11435", "box.local", "host.docker.internal", ""):
        assert web.is_local_name(host), host
    assert not web.is_local_name("evil.example:11435") and not web.is_local_name("127.0.0.1.evil.example")
    assert web.is_local_name("ai.example", "https://ai.example/")
    settings.proxy_port = 0
    for key, host, wrapped in (("", "127.0.0.1", True), ("secret", "127.0.0.1", False), ("", "0.0.0.0", False)):
        settings.proxy_key, settings.proxy_host = key, host
        server, sock = _proxy_server(client.ctx)
        sock.close()
        assert isinstance(server.config.app, web.LocalNames) is wrapped


def test_unknown_host_is_refused():
    async def ok(scope, receive, send_):
        await send_({"type": "http.response.start", "status": 200, "headers": []})
        await send_({"type": "http.response.body", "body": b""})

    from starlette.testclient import TestClient

    c = TestClient(web.LocalNames(ok), base_url="http://127.0.0.1")
    assert c.get("/").status_code == 200
    assert c.get("/", headers={"Host": "evil.example"}).status_code == 403


def test_an_open_request_does_not_hold_up_a_restart(tmp_path):
    port = free_port()
    code = "import lokaleai.main as m; m.SERVER['timeout_graceful_shutdown'] = 1; m.main()"
    env = {**os.environ, "LAI_DATA_DIR": str(tmp_path), "LAI_HOST": "127.0.0.1", "LAI_PORT": str(port), "LAI_UPDATE_REPO": "off"}
    app = subprocess.Popen([sys.executable, "-c", code], env=env, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                s = socket.create_connection(("127.0.0.1", port))
                break
            except OSError:
                time.sleep(0.1)
        s.sendall(post("/api/auth/login", 50) + b"{")
        time.sleep(0.3)
        app.send_signal(signal.SIGTERM)
        app.wait(15)
        s.close()
    finally:
        app.kill()


def test_first_admin_still_fits(client):
    assert setup_admin(client).status_code == 200
