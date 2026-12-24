from __future__ import annotations

import shutil
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from lokaleai import helper
from lokaleai.config import Settings
from lokaleai.main import create_app
from lokaleai.security import totp_now
from tests.fake_ollama import make_app

FIX = Path(__file__).parent / "fixtures"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="session")
def fake_ollama():
    port = free_port()
    app = make_app()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", app
    server.should_exit = True


@pytest.fixture(autouse=True)
def _clear_rate_limits():
    from lokaleai import auth

    auth._FAILS.clear()
    yield
    auth._FAILS.clear()


@pytest.fixture
def settings(tmp_path, fake_ollama, monkeypatch):
    from lokaleai.plugins import models

    # Tests never reach the internet: the model registry points at a closed local port.
    monkeypatch.setattr(models, "REGISTRY", "http://127.0.0.1:9")
    monkeypatch.setenv("LAI_UPDATE_DIR", str(tmp_path))
    monkeypatch.setenv("LAI_SCRYPT_LOG2N", "14")  # fast hashes in tests; production uses 2^17
    s = Settings()
    s.data_dir = tmp_path
    s.ollama_url = fake_ollama[0]
    s.nvidia_smi = str(FIX / "nvidia-smi")
    s.ollama_log_cmd = str(FIX / "ollama-log")
    s.ollama_models_dir = str(tmp_path)
    s.admin_user = ""
    s.admin_password = ""
    s.update_repo = ""
    s.issue_repo = "jbogaert-labs/homeneuron"
    s.managed_by = ""
    s.oidc_issuer = ""
    s.allow_external_plugins = False
    s.proxy_enabled = False
    return s


class Browser(TestClient):
    """A browser with the app in it. It keeps the cookies, and the key that the page gets with a new session."""

    def __init__(self, app, **options):
        super().__init__(app, headers={"X-LAI": "1", "X-LAI-Page": "none"}, **options)

    def request(self, *args, **kwargs):
        r = super().request(*args, **kwargs)
        if "X-LAI-Page" in r.headers:
            self.headers["X-LAI-Page"] = r.headers["X-LAI-Page"]
        return r


@pytest.fixture
def client(settings):
    app = create_app(settings, start_background=False)
    with Browser(app) as c:
        c.ctx = app.state.ctx
        yield c


def setup_admin(client, username="admin", password="correct horse battery"):
    """First-run setup with the one-time setup token (generated because there is no bootstrap admin)."""
    token = client.ctx.state.get("setup_token", "")
    return client.post("/api/auth/setup", json={"username": username, "password": password, "token": token})


def last_code(secret):
    """The code of the previous time step. Not in the last second of a step: it would be too old when it arrives."""
    if time.time() % 30 > 29:
        time.sleep(1.01)
    return totp_now(secret, time.time() - 30)


@pytest.fixture
def admin(client):
    r = setup_admin(client)
    assert r.status_code == 200
    secret = client.post("/api/auth/totp/begin", json={"password": "correct horse battery"}).json()["secret"]
    # The previous time step (still accepted): later logins can then use the current code (no replay).
    assert client.post("/api/auth/totp/confirm", json={"code": last_code(secret)}).status_code == 200
    client.totp_secret = secret
    return client


FAKE = """#!/bin/sh
echo "$0 $*" >> "{log}"
[ -n "$FAIL" ] && exit 1
exit 0
"""


@pytest.fixture
def helper_env(tmp_path, monkeypatch):
    short = Path(tempfile.mkdtemp(prefix="lai", dir="/tmp"))  # unix socket paths must stay short
    log = tmp_path / "calls.log"
    for name in ("systemctl", "docker"):
        f = tmp_path / name
        f.write_text(FAKE.format(log=log))
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("LAI_HELPER_SOCKET", str(short / "h.sock"))
    monkeypatch.setenv("LAI_SERVICES_DIR", str(tmp_path / "services"))
    monkeypatch.setenv("LAI_HELPER_SYSTEMCTL", str(tmp_path / "systemctl"))
    monkeypatch.setenv("LAI_HELPER_DOCKER", str(tmp_path / "docker"))
    (tmp_path / "units.allow").write_text("# test allow-list\ncomfyui.service\npentest-orchestrator.service\n")
    monkeypatch.setenv("LAI_HELPER_UNIT_ALLOW", str(tmp_path / "units.allow"))
    monkeypatch.setenv("LAI_HELPER_PROTECTED", str(tmp_path / "protected"))
    cfg = helper.Config()
    cfg.services.mkdir()
    server = helper.make_server(cfg)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    yield cfg, log
    server.shutdown()
    server.server_close()
    shutil.rmtree(short, ignore_errors=True)
