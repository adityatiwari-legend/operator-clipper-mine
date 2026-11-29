"""Shared fixtures. Every test gets its own data folder and the file secret backend, so nothing touches real data,
the OS keychain or the network."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import clipper
from clipper import config as C
from clipper import secrets

ROOT = Path(clipper.__file__).resolve().parent.parent


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: runs ffmpeg end to end (still part of the normal run)")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CLIPPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CLIPPER_SECRETS", "file")
    from clipper import trends as _trends
    monkeypatch.setattr(_trends, "FEED_RETRY_PAUSE_S", 0.0)   # never sleep between feed retries in tests
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("VULTR_INFERENCE_API_KEY", raising=False)
    monkeypatch.delenv("VULTR_BASE_URL", raising=False)
    secrets.configure(directory=tmp_path / "data" / "secrets")      # never a previous test's folder
    secrets.forget_all_known()
    from clipper import ai
    ai.clear_vultr_cache()

    def no_real_cli(*a, **k):
        raise AssertionError("a test tried to run the real Claude Code CLI (that would be a real, paid call)")
    monkeypatch.setattr(ai, "_run_cli", no_real_cli)
    yield
    ai.clear_vultr_cache()
    secrets.forget_all_known()


@pytest.fixture
def cfg(tmp_path):
    c = C.load(str(ROOT / "config.example.toml"))
    c.ai.cli = str(tmp_path / "no-such-claude")        # the real CLI can never be found by accident
    c.ensure_dirs()
    return c


class Api:
    """Tiny client for an in-process review server (same cookie + headers the page sends)."""

    def __init__(self, srv):
        self.srv, self.base = srv, f"http://127.0.0.1:{srv.server_address[1]}"

    def call(self, method, path, body=None):
        data = json.dumps(body or {}).encode() if method == "POST" else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Cookie": f"clipper_ui={self.srv.ui_key}", "X-Review": "1", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body)


@pytest.fixture
def api(cfg):
    from clipper import review
    srv = review.make_server(cfg, port=0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t.start()
    try:
        yield Api(srv)
    finally:
        srv.shutdown()
        srv.server_close()
