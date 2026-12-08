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
def fake_api(monkeypatch):
    calls = []
    responses = []

    def _api(method, path, params=None, body=None):
        calls.append((method, path, params, body))
        return responses.pop(0)

    monkeypatch.setattr(server, "_api", _api)
    monkeypatch.setattr(server, "_team_id", lambda: "123")
    return calls, responses


def test_get_custom_fields_lists_dropdown_options(fake_api):
    calls, responses = fake_api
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


def test_get_custom_fields_empty_dropdown(fake_api):
    _, responses = fake_api
    responses.append((200, _task(value=None)))
    sprint = json.loads(server.get_custom_fields("86abc1xyz"))["custom_fields"][0]
    assert sprint["value"] is None and sprint["has_value"] is False and sprint["selected"] is None


def test_get_custom_fields_api_error(fake_api):
    _, responses = fake_api
    responses.append((404, {"err": "Task not found", "ECODE": "ITEM_015"}))
    out = json.loads(server.get_custom_fields("ABC-999"))
    assert out["status"] == 404 and out["detail"] == "Task not found"


def test_get_custom_fields_bad_task_id(fake_api):
    calls, _ = fake_api
    out = json.loads(server.get_custom_fields("not a task"))
    assert "Unrecognised task id" in out["error"] and calls == []
