"""What the metering proxy passes on, and to whom."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from lokaleai.plugins.usage import build_proxy


class Ollama(BaseHTTPRequestHandler):
    """Keeps the headers that it gets, and hands out a cookie."""

    def do_GET(self):
        self.server.seen.append(self.headers)
        self.send_response(200)
        self.send_header("Set-Cookie", "of=ollama; Path=/")
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def ollama(settings):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings.ollama_url = f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()


def proxy(client):
    return TestClient(build_proxy(client.ctx, client.ctx.plugins.plugins["usage"]))


def test_no_cookies(ollama, client):
    """Ollama has none. A browser sends those of this address along, and a client never gets those of another one."""
    with proxy(client) as pc:
        for headers in ({"Cookie": "lai_session=x"}, {}):
            r = pc.get("/api/tags", headers=headers)
            assert r.status_code == 200 and "set-cookie" not in r.headers
    assert [h.get("Cookie") for h in ollama.seen] == [None, None]
