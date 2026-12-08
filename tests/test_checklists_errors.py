"""Error paths of the checklist tools: API failures, partial writes and failed read-backs."""

import json

import server

TASK = "86abc1xyz"
CID = "aaaaaaaa-1111-2222-3333-444444444444"
I1 = "bbbbbbbb-1111-2222-3333-444444444444"
ERR = (500, {"err": "Internal error", "ECODE": "X_500"})


def seq(*responses):
    """A route that answers with each response in turn."""
    pending = list(responses)
    return lambda params, body: pending.pop(0)


def task_with(items=()):
    return (200, {"id": TASK, "checklists": [
        {"id": CID, "name": "release", "items": [{"id": i, "name": "x", "resolved": False} for i in items]}]})


def test_get_checklists_read_error(fake_api):
    fake_api.on("GET", f"/task/{TASK}", ERR)
    assert json.loads(server.get_checklists(TASK))["status"] == 500


def test_create_api_error_adds_no_items(fake_api):
    fake_api.on("POST", f"/task/{TASK}/checklist", ERR)
    out = json.loads(server.create_checklist(TASK, "release", ["build"]))
    assert out["status"] == 500
    assert fake_api.methods() == ["POST"]


def test_create_without_checklist_id_in_response_is_an_error(fake_api):
    fake_api.on("POST", f"/task/{TASK}/checklist", (200, {}))
    assert "error" in json.loads(server.create_checklist(TASK, "release"))


def test_create_reports_partial_checklist_when_an_item_fails(fake_api):
    fake_api.on("POST", f"/task/{TASK}/checklist", (200, {"checklist": {"id": CID, "items": []}}))
    fake_api.on("POST", f"/checklist/{CID}/checklist_item", seq(
        (200, {"checklist": {"id": CID, "items": [{"id": I1, "name": "build"}]}}), ERR))
    out = json.loads(server.create_checklist(TASK, "release", ["build", "ship"]))
    assert out["ok"] is False and out["checklist_id"] == CID
    assert out["item_ids"] == [I1] and out["failed_item"] == "ship"
    assert out["status"] == 500 and out["detail"] == "Internal error"
    assert "GET" not in fake_api.methods()


def test_create_read_back_error(fake_api):
    fake_api.on("POST", f"/task/{TASK}/checklist", (200, {"checklist": {"id": CID, "items": []}}))
    fake_api.on("GET", f"/task/{TASK}", ERR)
    out = json.loads(server.create_checklist(TASK, "release"))
    assert out["ok"] is True and out["write_status"] == 200
    assert out["read_back_error"]["status"] == 500


def test_update_rejects_blank_name_without_writing(fake_api):
    out = json.loads(server.update_checklist_item(CID, I1, name="   "))
    assert out["error"] == "name must not be empty" and fake_api.calls == []


def test_update_read_back_error(fake_api):
    fake_api.on("PUT", f"/checklist/{CID}/checklist_item/{I1}", (200, {"checklist": {"id": CID}}))
    fake_api.on("GET", f"/task/{TASK}", seq(task_with([I1]), ERR))
    out = json.loads(server.update_checklist_item(CID, I1, resolved=True, task_id=TASK))
    assert out["ok"] is True and out["write_status"] == 200
    assert out["read_back_error"]["status"] == 500


def test_delete_precheck_read_error_deletes_nothing(fake_api):
    fake_api.on("GET", f"/task/{TASK}", ERR)
    assert json.loads(server.delete_checklist(CID, task_id=TASK))["status"] == 500
    assert "DELETE" not in fake_api.methods()


def test_delete_item_api_error(fake_api):
    fake_api.on("GET", f"/task/{TASK}", task_with([I1]))
    fake_api.on("DELETE", f"/checklist/{CID}/checklist_item/{I1}", ERR)
    assert json.loads(server.delete_checklist_item(CID, I1, task_id=TASK))["status"] == 500


def test_delete_item_without_task_id_is_unverified(fake_api):
    fake_api.on("DELETE", f"/checklist/{CID}/checklist_item/{I1}", (200, {}))
    out = json.loads(server.delete_checklist_item(CID, I1))
    assert out["ok"] is True and out["verified"] is None
    assert fake_api.methods() == ["DELETE"]


def test_delete_item_read_back_error(fake_api):
    fake_api.on("GET", f"/task/{TASK}", seq(task_with([I1]), ERR))
    fake_api.on("DELETE", f"/checklist/{CID}/checklist_item/{I1}", (200, {}))
    out = json.loads(server.delete_checklist_item(CID, I1, task_id=TASK))
    assert out["ok"] is True and out["write_status"] == 200
    assert out["read_back_error"]["status"] == 500


def test_delete_checklist_api_error(fake_api):
    fake_api.on("DELETE", f"/checklist/{CID}", ERR)
    assert json.loads(server.delete_checklist(CID))["status"] == 500


def test_delete_checklist_read_back_error(fake_api):
    fake_api.on("GET", f"/task/{TASK}", seq(task_with(), ERR))
    fake_api.on("DELETE", f"/checklist/{CID}", (200, {}))
    out = json.loads(server.delete_checklist(CID, task_id=TASK))
    assert out["ok"] is True and out["write_status"] == 200
    assert out["read_back_error"]["status"] == 500


# --- verified must be false when the change did not land ----------------------------------

def test_update_not_landed_is_unverified(fake_api):
    fake_api.on("GET", f"/task/{TASK}", task_with([I1]))  # read-back still shows resolved: False
    fake_api.on("PUT", f"/checklist/{CID}/checklist_item/{I1}", (200, {"checklist": {"id": CID}}))
    out = json.loads(server.update_checklist_item(CID, I1, resolved=True, task_id=TASK))
    assert out["ok"] is True and out["verified"] is False


def test_update_not_landed_in_response_is_unverified(fake_api):
    unchanged = {"checklist": {"id": CID, "items": [{"id": I1, "name": "x", "resolved": False}]}}
    fake_api.on("PUT", f"/checklist/{CID}/checklist_item/{I1}", (200, unchanged))
    out = json.loads(server.update_checklist_item(CID, I1, resolved=True))
    assert out["verified_from"] == "update_response" and out["verified"] is False


def test_delete_item_still_present_is_unverified(fake_api):
    fake_api.on("GET", f"/task/{TASK}", task_with([I1]))
    fake_api.on("DELETE", f"/checklist/{CID}/checklist_item/{I1}", (200, {}))
    out = json.loads(server.delete_checklist_item(CID, I1, task_id=TASK))
    assert out["ok"] is True and out["verified"] is False


def test_delete_checklist_still_present_is_unverified(fake_api):
    fake_api.on("GET", f"/task/{TASK}", task_with())
    fake_api.on("DELETE", f"/checklist/{CID}", (200, {}))
    out = json.loads(server.delete_checklist(CID, task_id=TASK))
    assert out["ok"] is True and out["verified"] is False


# --- guards and edge cases -----------------------------------------------------------------

def test_update_on_wrong_task_writes_nothing(fake_api):
    fake_api.on("GET", f"/task/{TASK}", (200, {"id": TASK, "checklists": []}))
    out = json.loads(server.update_checklist_item(CID, I1, resolved=True, task_id=TASK))
    assert "nothing updated" in out["error"]
    assert fake_api.methods() == ["GET"]


def test_item_from_another_checklist_is_refused(fake_api):
    other = "cccccccc-1111-2222-3333-444444444444"
    fake_api.on("GET", f"/task/{TASK}", (200, {"id": TASK, "checklists": [
        {"id": CID, "name": "release", "items": []},
        {"id": other, "name": "qa", "items": [{"id": I1, "name": "x", "resolved": False}]}]}))
    out = json.loads(server.delete_checklist_item(CID, I1, task_id=TASK))
    assert "nothing deleted" in out["error"]
    assert "DELETE" not in fake_api.methods()


def test_items_are_ordered_by_orderindex_of_any_numeric_type(fake_api):
    fake_api.on("GET", f"/task/{TASK}", (200, {"id": TASK, "checklists": [{"id": CID, "name": "r", "items": [
        {"id": "c", "name": "third", "orderindex": "2"},
        {"id": "a", "name": "first", "orderindex": 0},
        {"id": "b", "name": "second", "orderindex": 1.0}]}]}))
    items = json.loads(server.get_checklists(TASK))["checklists"][0]["items"]
    assert [i["name"] for i in items] == ["first", "second", "third"]
