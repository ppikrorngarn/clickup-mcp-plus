"""Offline tests for get_custom_fields and clear_custom_field. No network."""

import json

import pytest

import server
from clickup_mcp_plus import core

FIELD = "11111111-2222-3333-4444-555555555555"
OTHER = "66666666-7777-8888-9999-000000000000"


def _task(value=2, field_id=FIELD):
    return {
        "id": "86abc1xyz",
        "custom_id": "ABC-123",
        "status": {"status": "open"},
        "custom_fields": [
            {"id": field_id, "name": "Sprint", "type": "drop_down",
             "type_config": {"options": [
                 {"id": "opt-a", "name": "1", "orderindex": 0},
                 {"id": "opt-b", "name": "2", "orderindex": 1},
                 {"id": "opt-c", "name": "3", "orderindex": 2},
             ]},
             **({"value": value} if value is not None else {})},
            {"id": OTHER, "name": "Notes", "type": "short_text", "value": "hello"},
        ],
    }


@pytest.fixture
def scripted_api(monkeypatch):
    calls = []
    responses = []

    def _api(method, path, params=None, body=None):
        calls.append((method, path, params, body))
        return responses.pop(0)

    monkeypatch.setattr(core, "_api", _api)
    monkeypatch.setattr(core, "_team_id", lambda: "123")
    return calls, responses


def test_get_custom_fields_lists_dropdown_options(scripted_api):
    calls, responses = scripted_api
    responses.append((200, _task(value=2)))
    out = json.loads(server.get_custom_fields("ABC-123"))
    assert calls == [("GET", "/task/ABC-123", {"custom_task_ids": "true", "team_id": "123"}, None)]
    assert out["task"] == "ABC-123"
    sprint, notes = out["custom_fields"]
    assert sprint["id"] == FIELD and sprint["type"] == "drop_down"
    assert sprint["options"] == [{"id": "opt-a", "name": "1"}, {"id": "opt-b", "name": "2"},
                                 {"id": "opt-c", "name": "3"}]
    assert sprint["selected"] == {"id": "opt-c", "name": "3"} and sprint["has_value"] is True
    assert notes == {"id": OTHER, "name": "Notes", "type": "short_text",
                     "value": "hello", "has_value": True}


def test_get_custom_fields_empty_dropdown(scripted_api):
    _, responses = scripted_api
    responses.append((200, _task(value=None)))
    sprint = json.loads(server.get_custom_fields("86abc1xyz"))["custom_fields"][0]
    assert sprint["value"] is None and sprint["has_value"] is False and sprint["selected"] is None


def test_get_custom_fields_api_error(scripted_api):
    _, responses = scripted_api
    responses.append((404, {"err": "Task not found", "ECODE": "ITEM_015"}))
    out = json.loads(server.get_custom_fields("ABC-999"))
    assert out["status"] == 404 and out["detail"] == "Task not found"


def test_get_custom_fields_bad_task_id(scripted_api):
    calls, _ = scripted_api
    out = json.loads(server.get_custom_fields("not a task"))
    assert "Unrecognised task id" in out["error"] and calls == []


def test_clear_custom_field_reads_first_then_deletes_and_verifies(scripted_api):
    calls, responses = scripted_api
    responses += [(200, _task(value=2)), (200, {}), (200, _task(value=None))]
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    params = {"custom_task_ids": "true", "team_id": "123"}
    assert calls == [("GET", "/task/ABC-123", params, None),
                     ("DELETE", f"/task/ABC-123/field/{FIELD}", params, None),
                     ("GET", "/task/ABC-123", params, None)]
    assert out == {"ok": True, "task": "ABC-123", "field_id": FIELD, "field": "Sprint",
                   "type": "drop_down", "previous_value": 2, "previous_option": {"id": "opt-c", "name": "3"},
                   "value": None, "verified": True}


def test_clear_custom_field_refuses_field_not_on_task(scripted_api):
    calls, responses = scripted_api
    responses.append((200, _task(field_id=OTHER.replace("6", "a"))))
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert out["error"] == "field_not_on_task" and "nothing was cleared" in out["detail"]
    assert [c[0] for c in calls] == ["GET"]


def test_clear_custom_field_already_empty_sends_nothing(scripted_api):
    calls, responses = scripted_api
    responses.append((200, _task(value=None)))
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert out["verified"] is True and out["previous_option"] is None
    assert "already empty" in out["detail"]
    assert [c[0] for c in calls] == ["GET"]


def test_clear_custom_field_keeps_previous_text_value(scripted_api):
    _, responses = scripted_api
    responses += [(200, _task()), (200, {}), (200, _task())]
    out = json.loads(server.clear_custom_field("ABC-123", OTHER))
    assert out["previous_value"] == "hello" and "previous_option" not in out
    assert out["verified"] is False and out["value"] == "hello"


def test_clear_custom_field_accepts_uppercase_field_id(scripted_api):
    calls, responses = scripted_api
    upper = "AAAAAAAA-2222-3333-4444-555555555555"
    responses += [(200, _task(field_id=upper.lower())), (200, {}),
                  (200, _task(value=None, field_id=upper.lower()))]
    out = json.loads(server.clear_custom_field("86abc1xyz", upper))
    assert out["verified"] is True and out["field_id"] == upper.lower()
    assert calls[1][1] == f"/task/86abc1xyz/field/{upper.lower()}"


def test_clear_custom_field_reports_value_still_set(scripted_api):
    _, responses = scripted_api
    responses += [(200, _task(value=2)), (200, {}), (200, _task(value=2))]
    out = json.loads(server.clear_custom_field("86abc1xyz", FIELD))
    assert out["verified"] is False and out["value"] == 2


def test_clear_custom_field_field_missing_after_write(scripted_api):
    _, responses = scripted_api
    responses += [(200, _task(value=2)), (200, {}), (200, _task(field_id=OTHER.replace("6", "a")))]
    out = json.loads(server.clear_custom_field("86abc1xyz", FIELD))
    assert out["verified"] is False and "not found" in out["detail"]


def test_clear_custom_field_api_error_skips_read_back(scripted_api):
    calls, responses = scripted_api
    responses += [(200, _task(value=2)), (400, {"err": "Custom field not found", "ECODE": "FIELD_001"})]
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert out["status"] == 400 and out["detail"] == "Custom field not found"
    assert out["field_id"] == FIELD
    assert [c[0] for c in calls] == ["GET", "DELETE"]


def test_clear_custom_field_first_read_error_clears_nothing(scripted_api):
    calls, responses = scripted_api
    responses.append((404, {"err": "Task not found"}))
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert out["status"] == 404 and [c[0] for c in calls] == ["GET"]


def test_clear_custom_field_read_back_error(scripted_api):
    _, responses = scripted_api
    responses += [(200, _task(value=2)), (200, {}), (500, {"err": "boom"})]
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert out["ok"] is True and out["read_back_error"]["status"] == 500
    assert out["previous_option"] == {"id": "opt-c", "name": "3"}


@pytest.mark.parametrize("bad", ["", "Sprint", "1234", f"{FIELD}/x"])
def test_clear_custom_field_rejects_bad_field_id(scripted_api, bad):
    calls, _ = scripted_api
    out = json.loads(server.clear_custom_field("ABC-123", bad))
    assert "field_id" in out["error"] and calls == []


def test_clear_custom_field_bad_task_id(scripted_api):
    calls, _ = scripted_api
    out = json.loads(server.clear_custom_field("nope nope", FIELD))
    assert "Unrecognised task id" in out["error"] and calls == []


def test_get_custom_fields_unknown_option_value(scripted_api):
    calls, responses = scripted_api
    responses.append((200, _task(value=99)))
    field = json.loads(server.get_custom_fields("86abc1xyz"))["custom_fields"][0]
    assert field["has_value"] is True and field["selected"] is None


def test_dropdown_value_as_option_id_and_empty_list(scripted_api):
    _, responses = scripted_api
    task = _task(value="opt-b")
    task["custom_fields"].append({"id": FIELD.replace("1", "b"), "name": "Labels",
                                  "type": "labels", "value": []})
    task["custom_fields"].append({"id": FIELD.replace("1", "c"), "name": "Odd", "type": "drop_down",
                                  "type_config": None, "value": 1})
    responses.append((200, task))
    sprint, _, labels, odd = json.loads(server.get_custom_fields("86abc1xyz"))["custom_fields"]
    assert sprint["selected"] == {"id": "opt-b", "name": "2"}
    assert labels["has_value"] is False
    assert odd["options"] == [] and odd["selected"] is None


def test_custom_field_tools_are_registered():
    import asyncio
    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert {"get_custom_fields", "clear_custom_field"} <= names


@pytest.mark.parametrize("value", [0, False, "0"])
def test_falsy_values_still_count_as_set(scripted_api, value):
    calls, responses = scripted_api
    task = _task()
    task["custom_fields"][1]["value"] = value
    responses += [(200, task), (200, {}), (200, _task())]
    out = json.loads(server.clear_custom_field("ABC-123", OTHER))
    assert out["previous_value"] == value and "already empty" not in out.get("detail", "")
    assert [c[0] for c in calls] == ["GET", "DELETE", "GET"]
