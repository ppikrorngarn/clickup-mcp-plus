"""Offline tests for the checklist tools. server._api is replaced; no network."""

import json

import pytest

import server
from clickup_mcp_plus import core

TASK = "86abc1xyz"
OTHER = "86xyz9abc"
CID = "aaaaaaaa-1111-2222-3333-444444444444"
I1 = "bbbbbbbb-1111-2222-3333-444444444444"
I2 = "cccccccc-1111-2222-3333-444444444444"


class FakeClickUp:
    """Minimal in-memory model of the checklist endpoints and the task GET."""

    def __init__(self):
        self.checklists: list[dict] = []
        self.calls: list[tuple] = []
        self._ids = iter([CID, I1, I2, "dddddddd-1111-2222-3333-444444444444"])

    def _cl(self, cid):
        return next(c for c in self.checklists if c["id"] == cid)

    def __call__(self, method, path, params=None, body=None):
        self.calls.append((method, path, params, body))
        if method == "GET" and path == f"/task/{TASK}":
            return 200, {"id": TASK, "custom_id": None, "checklists": self.checklists}
        if method == "GET" and path == f"/task/{OTHER}":
            return 200, {"id": OTHER, "custom_id": None, "checklists": []}
        if method == "POST" and path == f"/task/{TASK}/checklist":
            cl = {"id": next(self._ids), "name": body["name"], "resolved": 0,
                  "unresolved": 0, "items": []}
            self.checklists.append(cl)
            return 200, {"checklist": cl}
        parts = path.strip("/").split("/")
        if parts[0] == "checklist":
            cl = self._cl(parts[1])
            if method == "POST" and parts[2:] == ["checklist_item"]:
                cl["items"].append({"id": next(self._ids), "name": body["name"],
                                    "orderindex": len(cl["items"]), "resolved": False,
                                    "parent": None})
                return 200, {"checklist": cl}
            if method == "PUT" and len(parts) == 4:
                item = next(i for i in cl["items"] if i["id"] == parts[3])
                item.update(body)
                return 200, {"checklist": cl}
            if method == "DELETE" and len(parts) == 4:
                cl["items"] = [i for i in cl["items"] if i["id"] != parts[3]]
                return 200, {}
            if method == "DELETE" and len(parts) == 2:
                self.checklists.remove(cl)
                return 200, {}
        return 404, {"err": "not found", "ECODE": "X"}


@pytest.fixture
def fake(monkeypatch):
    f = FakeClickUp()
    monkeypatch.setattr(core, "_api", f)
    return f


def test_full_lifecycle(fake):
    assert json.loads(server.get_checklists(TASK))["checklists"] == []

    created = json.loads(server.create_checklist(TASK, "Release", ["build", "ship"]))
    assert created["verified"] is True
    assert created["checklist_id"] == CID
    assert created["item_ids"] == [I1, I2]
    assert [i["name"] for i in created["checklist"]["items"]] == ["build", "ship"]

    res = json.loads(server.update_checklist_item(CID, I1, resolved=True))
    assert res["verified"] is True and res["verified_from"] == "update_response"
    assert fake.calls[-1] == ("PUT", f"/checklist/{CID}/checklist_item/{I1}", None,
                              {"resolved": True})

    res = json.loads(server.update_checklist_item(CID, I2, name="ship it", task_id=TASK))
    assert res["verified"] is True and res["verified_from"] == "task_read_back"
    assert res["item"]["name"] == "ship it"

    listed = json.loads(server.get_checklists(TASK))["checklists"][0]
    assert [(i["name"], i["resolved"]) for i in listed["items"]] == [("build", True),
                                                                    ("ship it", False)]

    assert json.loads(server.delete_checklist_item(CID, I2, task_id=TASK))["verified"] is True
    assert json.loads(server.delete_checklist(CID, task_id=TASK))["verified"] is True
    assert json.loads(server.get_checklists(TASK))["checklists"] == []


def test_custom_id_uses_custom_task_id_params(fake, monkeypatch):
    monkeypatch.setattr(core, "_team_id", lambda: "1234")
    seen = []

    def api(method, path, params=None, body=None):
        seen.append((method, path, params))
        if method == "POST":
            return 200, {"checklist": {"id": CID, "name": body["name"], "items": []}}
        return 200, {"id": TASK, "custom_id": "ABC-123",
                     "checklists": [{"id": CID, "name": "x", "items": []}]}

    monkeypatch.setattr(core, "_api", api)
    out = json.loads(server.create_checklist("abc-123", "x"))
    assert out["verified"] is True and out["item_ids"] == []
    assert seen[0] == ("POST", "/task/ABC-123/checklist",
                       {"custom_task_ids": "true", "team_id": "1234"})


def test_verified_false_when_read_back_misses_checklist(monkeypatch):
    def api(method, path, params=None, body=None):
        if method == "POST":
            return 200, {"checklist": {"id": CID, "name": "x", "items": []}}
        return 200, {"id": TASK, "checklists": []}

    monkeypatch.setattr(core, "_api", api)
    assert json.loads(server.create_checklist(TASK, "x"))["verified"] is False


def test_delete_without_task_id_is_unverified(fake):
    server.create_checklist(TASK, "x", ["a"])
    out = json.loads(server.delete_checklist(CID))
    assert out["ok"] is True and out["verified"] is None


def test_api_error_is_reported(monkeypatch):
    monkeypatch.setattr(core, "_api",
                        lambda *a, **k: (401, {"err": "Token invalid", "ECODE": "OAUTH_025"}))
    out = json.loads(server.update_checklist_item(CID, I1, resolved=False))
    assert out["status"] == 401 and out["detail"] == "Token invalid"


@pytest.mark.parametrize("call", [
    lambda: server.create_checklist(TASK, "  "),
    lambda: server.create_checklist(TASK, "x", ["ok", ""]),
    lambda: server.create_checklist("not a task id!", "x"),
    lambda: server.update_checklist_item(CID, I1),
    lambda: server.update_checklist_item("../team", I1, resolved=True),
    lambda: server.delete_checklist_item(CID, "a/b"),
    lambda: server.delete_checklist(""),
])
def test_bad_input_never_calls_api(monkeypatch, call):
    def boom(*a, **k):
        raise AssertionError("API must not be called")

    monkeypatch.setattr(core, "_api", boom)
    assert "error" in json.loads(call())


def _make_checklist():
    return json.loads(server.create_checklist(TASK, "release", ["build", "ship"]))


def test_delete_checklist_wrong_task_deletes_nothing(fake):
    created = _make_checklist()
    out = json.loads(server.delete_checklist(created["checklist_id"], task_id=OTHER))
    assert "nothing deleted" in out["error"]
    assert not any(c[0] == "DELETE" for c in fake.calls)
    assert len(fake.checklists) == 1


def test_delete_item_wrong_task_deletes_nothing(fake):
    created = _make_checklist()
    out = json.loads(server.delete_checklist_item(created["checklist_id"], created["item_ids"][0],
                                                  task_id=OTHER))
    assert "nothing deleted" in out["error"]
    assert not any(c[0] == "DELETE" for c in fake.calls)


def test_delete_item_not_in_checklist_deletes_nothing(fake):
    created = _make_checklist()
    missing = "eeeeeeee-1111-2222-3333-444444444444"
    out = json.loads(server.delete_checklist_item(created["checklist_id"], missing, task_id=TASK))
    assert "nothing deleted" in out["error"]
    assert not any(c[0] == "DELETE" for c in fake.calls)


def test_delete_checklist_right_task_verified(fake):
    created = _make_checklist()
    out = json.loads(server.delete_checklist(created["checklist_id"], task_id=TASK))
    assert out["verified"] is True and fake.checklists == []


def test_duplicate_item_names_get_distinct_ids(fake):
    out = json.loads(server.create_checklist(TASK, "release", ["dup", "dup"]))
    assert out["verified"] is True
    assert len(set(out["item_ids"])) == 2 and None not in out["item_ids"]


def test_update_both_fields_at_once(fake):
    created = json.loads(server.create_checklist(TASK, "release", ["build"]))
    out = json.loads(server.update_checklist_item(created["checklist_id"], created["item_ids"][0],
                                                  resolved=True, name="build v2", task_id=TASK))
    assert out["requested"] == {"resolved": True, "name": "build v2"}
    assert out["item"]["name"] == "build v2" and out["item"]["resolved"] is True
    assert out["verified"] is True


def test_checklist_tools_are_registered():
    import asyncio
    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert {"get_checklists", "create_checklist", "update_checklist_item",
            "delete_checklist_item", "delete_checklist"} <= names
