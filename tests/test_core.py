"""Shared helpers: token loading, the HTTP wrapper, workspace id, task ids, error shaping."""

import json

import pytest

import server
from clickup_mcp_plus import core
from clickup_mcp_plus import points as points_mod


# --- _token -------------------------------------------------------------------------------

def test_token_from_env(monkeypatch):
    monkeypatch.setenv("CLICKUP_API_TOKEN", "  pk_env  ")
    assert core._token() == "pk_env"


def test_env_token_wins_over_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("CLICKUP_API_TOKEN=pk_file\n")
    monkeypatch.setenv("CLICKUP_ENV_FILE", str(env_file))
    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_env")
    assert core._token() == "pk_env"


@pytest.mark.parametrize("line", [
    "CLICKUP_API_TOKEN=pk_file",
    "export CLICKUP_API_TOKEN=pk_file",
    'CLICKUP_API_TOKEN="pk_file"',
    "  CLICKUP_API_TOKEN = 'pk_file'  ",
    "CLICKUP_API_TOKEN=pk_file # personal token",
    'CLICKUP_API_TOKEN="pk_file"  # quoted, then a comment',
    "CLICKUP_API_TOKEN=pk_file#comment",
])
def test_token_from_env_file(monkeypatch, tmp_path, line):
    env_file = tmp_path / ".env"
    env_file.write_text(f"OTHER=1\n{line}\n")
    monkeypatch.setenv("CLICKUP_ENV_FILE", str(env_file))
    assert core._token() == "pk_file"


def test_env_file_saved_with_a_bom(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("CLICKUP_API_TOKEN=pk_file\n", encoding="utf-8-sig")
    monkeypatch.setenv("CLICKUP_ENV_FILE", str(env_file))
    assert core._token() == "pk_file"


def test_unreadable_env_file_means_no_token(monkeypatch, tmp_path):
    monkeypatch.setenv("CLICKUP_ENV_FILE", str(tmp_path))  # a directory: open() raises OSError
    assert core._token() is None


def test_no_token_anywhere(monkeypatch, tmp_path):
    assert core._token() is None
    monkeypatch.setenv("CLICKUP_ENV_FILE", str(tmp_path / "missing.env"))
    assert core._token() is None
    (tmp_path / "empty.env").write_text("OTHER=1\n")
    monkeypatch.setenv("CLICKUP_ENV_FILE", str(tmp_path / "empty.env"))
    assert core._token() is None


# --- _api ---------------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status, payload=None, text="", headers=None):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def test_api_without_token_makes_no_request(monkeypatch):
    monkeypatch.setattr(core.requests, "request",
                        lambda *a, **k: pytest.fail("must not call the network without a token"))
    status, data = core._api("GET", "/team")
    assert status == 0 and data["error"] == "no_token"


def test_api_sends_token_and_returns_json(monkeypatch):
    seen = {}

    def request(method, url, headers, params, json, timeout):
        seen.update(method=method, url=url, headers=headers, params=params, body=json)
        return FakeResponse(200, {"ok": 1})

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setattr(core.requests, "request", request)
    status, data = core._api("PUT", "/task/abc", params={"a": "1"}, body={"points": 2})
    assert (status, data) == (200, {"ok": 1})
    assert seen["url"] == "https://api.clickup.com/api/v2/task/abc"
    assert seen["headers"]["Authorization"] == "pk_test"
    assert seen["headers"]["Content-Type"] == "application/json"
    assert seen["params"] == {"a": "1"} and seen["body"] == {"points": 2}


def test_api_non_json_body(monkeypatch):
    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setattr(core.requests, "request",
                        lambda *a, **k: FakeResponse(502, None, "<html>Bad gateway</html>"))
    status, data = core._api("GET", "/team")
    assert status == 502 and data["error"] == "invalid_json" and "Bad gateway" in data["body"]


def test_api_network_error_is_returned_not_raised(monkeypatch):
    def request(*a, **k):
        raise core.requests.ConnectionError("connection reset")

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_secret")
    monkeypatch.setattr(core.requests, "request", request)
    status, data = core._api("GET", "/team")
    assert (status, data) == (0, {"error": "network", "detail": "ConnectionError: connection reset"})
    assert "pk_secret" not in json.dumps(data)


def test_api_timeout_is_returned_not_raised(monkeypatch):
    def request(*a, **k):
        raise core.requests.Timeout("read timed out")

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setattr(core.requests, "request", request)
    assert core._api("GET", "/team")[1]["detail"] == "Timeout: read timed out"


@pytest.mark.parametrize("token", ["pk_SECRET\nX", "pk_SECRET X", "pk_SE\tCRET", "pk_\u4e2dSECRET"])
def test_malformed_token_is_refused_without_echoing_it(monkeypatch, token):
    monkeypatch.setenv("CLICKUP_API_TOKEN", token)
    monkeypatch.setattr(core.requests, "request",
                        lambda *a, **k: pytest.fail("must not send a malformed token"))
    status, data = core._api("GET", "/team")
    assert status == 0 and data["error"] == "invalid_token"
    assert "SECRET" not in json.dumps(data)


def test_network_error_detail_never_contains_the_token(monkeypatch):
    def request(*a, headers, **k):
        raise core.requests.ConnectionError(f"bad header {headers['Authorization']!r}")

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_SECRET")
    monkeypatch.setattr(core.requests, "request", request)
    status, data = core._api("GET", "/team")
    assert status == 0 and "pk_SECRET" not in data["detail"] and "[token]" in data["detail"]


# --- _team_id -----------------------------------------------------------------------------

def test_team_id_from_env_skips_lookup(monkeypatch, fake_api):
    monkeypatch.setenv("CLICKUP_TEAM_ID", " 123 ")
    assert core._team_id() == "123"
    assert fake_api.calls == []


def test_team_id_discovered_once_and_cached(fake_api):
    fake_api.on("GET", "/team", (200, {"teams": [{"id": 456}]}))
    assert core._team_id() == "456"
    assert core._team_id() == "456"
    assert len(fake_api.calls) == 1


def test_team_id_ambiguous(fake_api):
    fake_api.on("GET", "/team", (200, {"teams": [{"id": 1}, {"id": 2}]}))
    with pytest.raises(ValueError, match="sees 2 workspaces"):
        core._team_id()


def test_team_id_lookup_failure_names_the_cause(fake_api):
    fake_api.on("GET", "/team", (0, {"error": "no_token", "detail": "Set CLICKUP_API_TOKEN"}))
    with pytest.raises(ValueError, match="Set CLICKUP_API_TOKEN"):
        core._team_id()


# --- _task_path ---------------------------------------------------------------------------

def test_custom_id_is_uppercased_with_team_params(monkeypatch):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    path, params = core._task_path(" abc-42 ")
    assert path == "/task/ABC-42"
    assert params == {"custom_task_ids": "true", "team_id": "123"}


def test_short_id_needs_no_params():
    assert core._task_path("86abc1xyz") == ("/task/86abc1xyz", {})


def test_short_id_is_sent_exactly_as_given():
    assert core._task_path(" 86ABC1xyz ") == ("/task/86ABC1xyz", {})


@pytest.mark.parametrize("bad", ["", "abc", "ABC-", "ABC-12x", "86abc/../x", "a" * 20])
def test_invalid_task_ids(bad):
    with pytest.raises(ValueError, match="Unrecognised task id"):
        core._task_path(bad)


# --- _points_of, _points_error, _err ------------------------------------------------------

@pytest.mark.parametrize("data, expected", [
    ({"points": 3}, 3.0),
    ({"points": 2.5}, 2.5),
    ({"points": {"current": 5}}, 5),
    ({"points": None}, None),
    ({}, None),
])
def test_points_of(data, expected):
    assert points_mod._points_of(data) == expected


def test_points_of_returns_float_for_plain_numbers():
    assert isinstance(points_mod._points_of({"points": 3}), float)


@pytest.mark.parametrize("points", [0.5, 1, 2.5, 40])
def test_points_error_accepts(points):
    assert points_mod._points_error(points) is None


@pytest.mark.parametrize("points", [0, -1, 40.5, 41, "3", None, True,
                                    float("nan"), float("inf"), float("-inf")])
def test_points_error_rejects_out_of_range_and_non_numbers(points):
    assert points_mod._points_error(points) == "points must be a number from 0.5 to 40"


@pytest.mark.parametrize("points", [0.3, 1.25, 2.7])
def test_points_error_rejects_non_half_steps(points):
    assert "0.5 steps" in points_mod._points_error(points)


def test_err_includes_detail_only_when_present():
    assert json.loads(core._err(404, {"err": "Task not found"})) == {
        "error": "unknown", "status": 404, "detail": "Task not found"}
    assert json.loads(core._err(500, {})) == {"error": "unknown", "status": 500}
    assert json.loads(core._err(404, {"err": "Task not found", "ECODE": "ITEM_015"})) == {
        "error": "ITEM_015", "status": 404, "detail": "Task not found"}


def test_both_tools_are_registered():
    import asyncio
    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert {"get_sprint_points", "set_sprint_points", "set_sprint_points_bulk"} <= names


@pytest.mark.parametrize("text, expected", [
    ("CLICKUP_API_TOKEN=\nCLICKUP_API_TOKEN=pk_real\n", "pk_real"),
    ("CLICKUP_API_TOKEN= # old\nCLICKUP_API_TOKEN=pk_real\n", "pk_real"),
    ("CLICKUP_API_TOKEN=\"pk_file'\n", None),
    ("CLICKUP_API_TOKEN='pk_file\n", None),
    ("# CLICKUP_API_TOKEN=pk_old\nCLICKUP_API_TOKEN=pk_new\n", "pk_new"),
    ("CLICKUP_API_TOKEN=pk_file\r\n", "pk_file"),
])
def test_env_file_edge_cases(monkeypatch, tmp_path, text, expected):
    env_file = tmp_path / ".env"
    env_file.write_bytes(text.encode())
    monkeypatch.setenv("CLICKUP_ENV_FILE", str(env_file))
    assert core._token() == expected
