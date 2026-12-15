"""Shared test setup. Every test runs offline: core._api is replaced by a fake."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Tools register at import time, so a CLICKUP_TOOLSETS from the developer's shell must go first.
os.environ.pop("CLICKUP_TOOLSETS", None)

import server  # noqa: E402
from clickup_mcp_plus import core, dates, members  # noqa: E402


class FakeApi:
    """Stands in for core._api. Register responses per (method, path); every call is recorded.

    A response is a (status, body) tuple, or a callable taking (params, body) and returning one.
    Unregistered requests return 404 so a test fails loudly instead of hitting the network.
    """

    def __init__(self):
        self.routes = {}
        self.calls = []

    def on(self, method, path, response):
        self.routes[(method, path)] = response
        return self

    def __call__(self, method, path, params=None, body=None):
        self.calls.append((method, path, params, body))
        response = self.routes.get((method, path))
        if response is None:
            return 404, {"err": f"no fake route for {method} {path}", "ECODE": "TEST_404"}
        return response(params, body) if callable(response) else response

    def methods(self):
        return [call[0] for call in self.calls]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Isolate every test from the developer's real token, workspace and cached ids."""
    for name in ("CLICKUP_API_TOKEN", "CLICKUP_ENV_FILE", "CLICKUP_TEAM_ID", "CLICKUP_UPLOAD_DIRS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(core, "_team_id_cache", None)
    monkeypatch.setattr(core, "_last_headers", {})
    monkeypatch.setattr(members, "_member_cache", {})
    monkeypatch.setattr(dates, "_user_tz_cache", None)


@pytest.fixture
def fake_api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(core, "_api", fake)
    return fake
