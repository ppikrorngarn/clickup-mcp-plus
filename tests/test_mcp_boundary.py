"""Tests through the real MCP call path (FastMCP argument validation), not direct function calls.

MCP clients send JSON; FastMCP validates it with pydantic before the tool runs. Calling the Python
function directly skips that step, so these tests check what a real client actually gets."""

import asyncio
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import server
from clickup_mcp_plus import core


def call(name, args):
    result = asyncio.run(server.mcp.call_tool(name, args))
    content = result[0] if isinstance(result, tuple) else result
    return json.loads(content[0].text)


@pytest.fixture
def points_api(monkeypatch):
    calls = []

    def _api(method, path, params=None, body=None):
        calls.append((method, path, body))
        if method == "PUT":
            return 200, {}
        return 200, {"id": "86abc1xyz", "points": 3, "status": {"status": "open"}}

    monkeypatch.setattr(core, "_api", _api)
    return calls


@pytest.mark.parametrize("points", [True, False, "3", "2.5", None, [3]])
def test_set_sprint_points_rejects_non_numbers_before_writing(points_api, points):
    with pytest.raises(ToolError):
        call("set_sprint_points", {"task_id": "86abc1xyz", "points": points})
    assert points_api == []


@pytest.mark.parametrize("points", [3, 2.5, 40])
def test_set_sprint_points_accepts_numbers(points_api, points):
    out = call("set_sprint_points", {"task_id": "86abc1xyz", "points": points})
    assert "error" not in out
    assert points_api[0] == ("PUT", "/task/86abc1xyz", {"points": float(points)})


@pytest.mark.parametrize("limit", [True, "3", 2.0])
def test_find_member_rejects_non_integer_limit(monkeypatch, limit):
    monkeypatch.setattr(core, "_api", lambda *a, **k: pytest.fail("must not call the API"))
    with pytest.raises(ToolError):
        call("find_member", {"query": "jo", "limit": limit})


def test_bulk_rejects_bool_points_inside_items(points_api):
    out = call("set_sprint_points_bulk", {"items": [{"task_id": "86abc1xyz", "points": True}]})
    assert out["error"] == "validation_failed" and points_api == []


def test_write_then_network_error_on_read_back_keeps_the_write(monkeypatch):
    def _api(method, path, params=None, body=None):
        if method == "PUT":
            return 200, {}
        return 0, {"error": "network", "detail": "ConnectionError: connection reset"}

    monkeypatch.setattr(core, "_api", _api)
    out = call("set_sprint_points", {"task_id": "86abc1xyz", "points": 3})
    assert out["ok"] is True
    assert out["read_back_error"] == {"error": "network", "status": 0,
                                      "detail": "ConnectionError: connection reset"}


@pytest.mark.parametrize("name, args", [
    ("get_sprint_points", {"task_id": "86abc1xyz"}),
    ("get_checklists", {"task_id": "86abc1xyz"}),
    ("get_custom_fields", {"task_id": "86abc1xyz"}),
    ("find_member", {"query": "jo"}),
])
def test_read_tools_report_network_errors_as_json(monkeypatch, name, args):
    def request(*a, **k):
        raise core.requests.ConnectionError("connection reset")

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    monkeypatch.setattr(core.requests, "request", request)
    out = call(name, args)
    assert out["error"] == "network" and out["status"] == 0


def test_null_status_does_not_crash(monkeypatch):
    monkeypatch.setattr(core, "_api", lambda *a, **k: (200, {"id": "86abc1xyz", "points": 2,
                                                               "status": None}))
    assert call("get_sprint_points", {"task_id": "86abc1xyz"})["status"] == ""


def test_set_sprint_points_with_null_status_does_not_crash(monkeypatch):
    monkeypatch.setattr(core, "_api", lambda m, *a, **k: (200, {}) if m == "PUT" else
                        (200, {"id": "86abc1xyz", "points": 2, "status": None}))
    out = call("set_sprint_points", {"task_id": "86abc1xyz", "points": 2})
    assert out["status"] == "" and out["verified"] is True


@pytest.mark.parametrize("resolved", ["yes", "no", 1, 0])
def test_update_checklist_item_rejects_non_boolean_resolved(monkeypatch, resolved):
    monkeypatch.setattr(core, "_api", lambda *a, **k: pytest.fail("must not call the API"))
    with pytest.raises(ToolError):
        call("update_checklist_item", {"checklist_id": "aaaaaaaa-1111-2222-3333-444444444444",
                                       "item_id": "bbbbbbbb-1111-2222-3333-444444444444",
                                       "resolved": resolved})
