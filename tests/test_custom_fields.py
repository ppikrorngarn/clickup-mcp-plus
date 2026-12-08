"""Offline tests for get_custom_fields and clear_custom_field. No network."""

import json

import pytest

import server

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

    monkeypatch.setattr(server, "_api", _api)
    monkeypatch.setattr(server, "_team_id", lambda: "123")
    return calls, responses


def test_get_custom_fields_lists_dropdown_options(scripted_api):
    calls, responses = scripted_api
    responses.append((200, _task(value=2)))
    out = json.loads(server.get_custom_fields("ABC-123"))
    assert calls == [("GET", "/task/ABC-123", {"custom_task_ids": "true", "team_id": "123"}, None)]
    assert out["task"] == "ABC-123"
    sprint, notes = out["custom_fields"]
    assert sprint["id"] == FIELD and sprint["type"] == "drop_down"
    assert sprint["options"] == ["1", "2", "3"]
    assert sprint["selected"] == "3" and sprint["has_value"] is True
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


def test_clear_custom_field_deletes_and_verifies(scripted_api):
    calls, responses = scripted_api
    responses += [(200, {}), (200, _task(value=None))]
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert calls[0] == ("DELETE", f"/task/ABC-123/field/{FIELD}",
                        {"custom_task_ids": "true", "team_id": "123"}, None)
    assert calls[1][0] == "GET"
    assert out == {"ok": True, "task": "ABC-123", "field_id": FIELD,
                   "field": "Sprint", "value": None, "verified": True}


def test_clear_custom_field_reports_value_still_set(scripted_api):
    _, responses = scripted_api
    responses += [(200, {}), (200, _task(value=2))]
    out = json.loads(server.clear_custom_field("86abc1xyz", FIELD))
    assert out["verified"] is False and out["value"] == 2


def test_clear_custom_field_field_missing_after_write(scripted_api):
    _, responses = scripted_api
    responses += [(200, {}), (200, _task(field_id=OTHER.replace("6", "a")))]
    out = json.loads(server.clear_custom_field("86abc1xyz", FIELD))
    assert out["verified"] is False and "not found" in out["detail"]


def test_clear_custom_field_api_error_skips_read_back(scripted_api):
    calls, responses = scripted_api
    responses.append((400, {"err": "Custom field not found", "ECODE": "FIELD_001"}))
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert out["status"] == 400 and out["detail"] == "Custom field not found"
    assert len(calls) == 1


def test_clear_custom_field_read_back_error(scripted_api):
    _, responses = scripted_api
    responses += [(200, {}), (500, {"err": "boom"})]
    out = json.loads(server.clear_custom_field("ABC-123", FIELD))
    assert out["ok"] is True and out["read_back_error"]["status"] == 500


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
