"""get_sprint_points and set_sprint_points."""

import json

import pytest

import server
from clickup_mcp_plus import points

TASK = "86abc1xyz"
PATH = f"/task/{TASK}"


def task(points, status="in progress"):
    return {"id": TASK, "custom_id": None, "points": points, "status": {"status": status}}


# --- get_sprint_points --------------------------------------------------------------------

def test_get_reads_points_and_status(fake_api):
    fake_api.on("GET", PATH, (200, task(3, "done")))
    assert json.loads(server.get_sprint_points(TASK)) == {
        "task": TASK, "points": 3.0, "status": "done"}
    assert fake_api.methods() == ["GET"]


def test_get_prefers_custom_id(monkeypatch, fake_api):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    fake_api.on("GET", "/task/ABC-7", (200, {**task(None), "custom_id": "ABC-7"}))
    out = json.loads(server.get_sprint_points("abc-7"))
    assert out["task"] == "ABC-7" and out["points"] is None
    assert fake_api.calls[0][2] == {"custom_task_ids": "true", "team_id": "123"}


def test_get_api_error(fake_api):
    fake_api.on("GET", PATH, (401, {"err": "Token invalid", "ECODE": "OAUTH_025"}))
    assert json.loads(server.get_sprint_points(TASK)) == {
        "error": "OAUTH_025", "status": 401, "detail": "Token invalid"}


def test_get_200_with_err_body_is_an_error(fake_api):
    fake_api.on("GET", PATH, (200, {"err": "Team not authorized", "ECODE": "OAUTH_027"}))
    assert json.loads(server.get_sprint_points(TASK)) == {
        "error": "OAUTH_027", "status": 200, "detail": "Team not authorized"}


def test_tools_without_a_token_say_so():
    for out in (server.get_sprint_points(TASK), server.set_sprint_points(TASK, 3)):
        data = json.loads(out)
        assert data["error"] == "no_token" and data["status"] == 0


def test_get_invalid_id_makes_no_request(fake_api):
    assert "Unrecognised task id" in json.loads(server.get_sprint_points("nope"))["error"]
    assert fake_api.calls == []


# --- set_sprint_points --------------------------------------------------------------------

def test_set_writes_then_verifies(fake_api):
    state = {"points": 2}

    def put(params, body):
        state["points"] = body["points"]
        return 200, {}

    fake_api.on("PUT", PATH, put).on("GET", PATH, lambda p, b: (200, task(state["points"])))
    out = json.loads(server.set_sprint_points(TASK, 3))
    assert out == {"ok": True, "task": TASK, "points": 3.0, "requested": 3,
                   "status": "in progress", "verified": True}
    assert fake_api.methods() == ["PUT", "GET"]
    assert fake_api.calls[0][3] == {"points": 3}


def test_set_reports_unverified_when_value_did_not_land(fake_api):
    fake_api.on("PUT", PATH, (200, {})).on("GET", PATH, (200, task(2)))
    out = json.loads(server.set_sprint_points(TASK, 3))
    assert out["ok"] is True and out["verified"] is False and out["points"] == 2.0


def test_set_write_error_skips_read_back(fake_api):
    fake_api.on("PUT", PATH, (403, {"err": "No access", "ECODE": "ACCESS_001"}))
    out = json.loads(server.set_sprint_points(TASK, 3))
    assert out["status"] == 403 and out["detail"] == "No access"
    assert fake_api.methods() == ["PUT"]


def test_set_200_with_err_body_skips_read_back(fake_api):
    fake_api.on("PUT", PATH, (200, {"err": "Points disabled", "ECODE": "FIELD_031"}))
    out = json.loads(server.set_sprint_points(TASK, 3))
    assert out["status"] == 200 and out["detail"] == "Points disabled"
    assert fake_api.methods() == ["PUT"]


def test_set_with_custom_id_sends_workspace_params(monkeypatch, fake_api):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    fake_api.on("PUT", "/task/ABC-7", (200, {}))
    fake_api.on("GET", "/task/ABC-7", (200, {**task(5), "custom_id": "ABC-7"}))
    out = json.loads(server.set_sprint_points("abc-7", 5))
    assert out["task"] == "ABC-7" and out["verified"] is True
    custom = {"custom_task_ids": "true", "team_id": "123"}
    assert [call[2] for call in fake_api.calls] == [custom, custom]


def test_set_read_back_error_is_reported(fake_api):
    fake_api.on("PUT", PATH, (200, {})).on("GET", PATH, (500, {"err": "Internal"}))
    out = json.loads(server.set_sprint_points(TASK, 3))
    assert out["ok"] is True and out["write_status"] == 200
    assert out["read_back_error"]["status"] == 500


@pytest.mark.parametrize("points", [0, 41, 1.3, float("nan"), float("inf"), True, "3"])
def test_set_rejects_bad_points_without_writing(fake_api, points):
    assert "error" in json.loads(server.set_sprint_points(TASK, points))
    assert fake_api.calls == []


def test_set_rejects_bad_task_id_without_writing(fake_api):
    assert "Unrecognised task id" in json.loads(server.set_sprint_points("bad id", 3))["error"]
    assert fake_api.calls == []


def test_set_retries_once_after_a_rate_limit(fake_api, monkeypatch):
    sleeps = []
    monkeypatch.setattr(points.time, "sleep", sleeps.append)
    puts = iter([(429, {"err": "Rate limit reached", "ECODE": "APP_002"}), (200, {})])
    fake_api.on("PUT", PATH, lambda params, body: next(puts))
    fake_api.on("GET", PATH, (200, {"id": "86abc1xyz", "points": 3, "status": {"status": "open"}}))
    out = json.loads(server.set_sprint_points("86abc1xyz", 3))
    assert out["verified"] is True and len(sleeps) == 1


def test_set_reports_a_second_rate_limit(fake_api, monkeypatch):
    monkeypatch.setattr(points.time, "sleep", lambda s: None)
    fake_api.on("PUT", PATH, (429, {"err": "Rate limit reached", "ECODE": "APP_002"}))
    out = json.loads(server.set_sprint_points("86abc1xyz", 3))
    assert out == {"error": "APP_002", "status": 429, "detail": "Rate limit reached"}
    assert [c[0] for c in fake_api.calls] == ["PUT", "PUT"]
