"""Offline tests for get_task_lists. No network."""

import json

import server

HOME = {"id": "901", "name": "GH - Q4", "access": True}


def _task(**extra):
    return {"id": "86abc1xyz", "custom_id": "ABC-123", "list": HOME, **extra}


def test_home_and_other_lists(fake_api):
    fake_api.on("GET", "/task/86abc1xyz", (200, _task(locations=[
        {"id": "838", "name": "Sprint 55"}, {"id": 837, "name": "Sprint 54"}])))
    out = json.loads(server.get_task_lists("86abc1xyz"))
    assert out == {"task": "ABC-123", "home_list": {"id": "901", "name": "GH - Q4"},
                   "other_lists": [{"id": "838", "name": "Sprint 55"},
                                   {"id": "837", "name": "Sprint 54"}],
                   "list_count": 3}


def test_task_on_its_home_list_only(fake_api):
    fake_api.on("GET", "/task/86abc1xyz", (200, _task(locations=[])))
    out = json.loads(server.get_task_lists("86abc1xyz"))
    assert out["other_lists"] == [] and out["list_count"] == 1


def test_missing_locations_and_duplicates_are_tolerated(fake_api):
    fake_api.on("GET", "/task/86abc1xyz", (200, _task(locations=[
        HOME, {"id": "838", "name": "Sprint 55"}, {"id": "838", "name": "Sprint 55"},
        {"name": "no id"}, None])))
    out = json.loads(server.get_task_lists("86abc1xyz"))
    assert out["other_lists"] == [{"id": "838", "name": "Sprint 55"}] and out["list_count"] == 2
    fake_api.on("GET", "/task/86abc1xyz", (200, {"id": "86abc1xyz"}))
    out = json.loads(server.get_task_lists("86abc1xyz"))
    assert out == {"task": "86abc1xyz", "home_list": None, "other_lists": [], "list_count": 0}


def test_custom_id_uses_team_params(monkeypatch, fake_api):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    fake_api.on("GET", "/task/ABC-123", (200, _task()))
    json.loads(server.get_task_lists("abc-123"))
    assert fake_api.calls == [("GET", "/task/ABC-123",
                               {"custom_task_ids": "true", "team_id": "123"}, None)]


def test_api_error_is_reported(fake_api):
    fake_api.on("GET", "/task/86abc1xyz", (404, {"err": "Task not found", "ECODE": "ITEM_015"}))
    assert json.loads(server.get_task_lists("86abc1xyz")) == {
        "error": "ITEM_015", "status": 404, "detail": "Task not found"}


def test_invalid_task_id_makes_no_request(fake_api):
    assert "Unrecognised task id" in json.loads(server.get_task_lists("../x"))["error"]
    assert fake_api.calls == []


def test_non_ascii_names_are_not_escaped(fake_api):
    fake_api.on("GET", "/task/86abc1xyz", (200, _task(locations=[{"id": "9", "name": "สปรินต์ 55"}])))
    raw = server.get_task_lists("86abc1xyz")
    assert "สปรินต์ 55" in raw
