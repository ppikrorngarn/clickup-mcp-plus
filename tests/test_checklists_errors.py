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


# --- id case and odd orderindex values --------------------------------------------------

CID = "aaaaaaaa-1111-2222-3333-444444444444"
IID = "bbbbbbbb-1111-2222-3333-444444444444"


def _task_with_checklist(items):
    return (200, {"id": "86abc1xyz", "checklists": [{"id": CID, "name": "Plan", "items": items}]})


def test_uppercase_checklist_id_is_found_on_the_task(fake_api):
    fake_api.on("DELETE", f"/checklist/{CID}", (200, {}))
    reads = iter([_task_with_checklist([]), (200, {"id": "86abc1xyz", "checklists": []})])
    fake_api.on("GET", "/task/86abc1xyz", lambda params, body: next(reads))
    out = json.loads(server.delete_checklist(CID.upper(), task_id="86abc1xyz"))
    assert out["verified"] is True
    assert ("DELETE", f"/checklist/{CID}", None, None) in fake_api.calls


def test_uppercase_item_id_is_found_in_the_checklist(fake_api):
    item = {"id": IID, "name": "a", "resolved": False, "orderindex": 0}
    reads = iter([_task_with_checklist([item]), _task_with_checklist([])])
    fake_api.on("GET", "/task/86abc1xyz", lambda params, body: next(reads))
    fake_api.on("DELETE", f"/checklist/{CID}/checklist_item/{IID}", (200, {}))
    out = json.loads(server.delete_checklist_item(CID.upper(), IID.upper(), task_id="86abc1xyz"))
    assert out["verified"] is True


def test_odd_orderindex_values_do_not_crash(fake_api):
    items = [{"id": "i1", "name": "last", "orderindex": "abc"},
             {"id": "i2", "name": "second", "orderindex": "2"},
             {"id": "i3", "name": "first", "orderindex": None}]
    fake_api.on("GET", "/task/86abc1xyz", _task_with_checklist(items))
    out = json.loads(server.get_checklists("86abc1xyz"))
    assert [i["name"] for i in out["checklists"][0]["items"]] == ["first", "second", "last"]


def test_delete_item_still_present_in_other_case_is_not_verified(fake_api):
    item = {"id": IID, "name": "a", "resolved": False, "orderindex": 0}
    upper_item = {**item, "id": IID.upper()}
    reads = iter([_task_with_checklist([item]), _task_with_checklist([upper_item])])
    fake_api.on("GET", "/task/86abc1xyz", lambda params, body: next(reads))
    fake_api.on("DELETE", f"/checklist/{CID}/checklist_item/{IID}", (200, {}))
    out = json.loads(server.delete_checklist_item(CID, IID, task_id="86abc1xyz"))
    assert out["verified"] is False


def test_create_checklist_matches_ids_in_any_case(fake_api):
    item = {"id": IID, "name": "a", "resolved": False, "orderindex": 0}
    fake_api.on("POST", "/task/86abc1xyz/checklist",
                (200, {"checklist": {"id": CID.upper(), "name": "Plan", "items": []}}))
    fake_api.on("POST", f"/checklist/{CID}/checklist_item",
                (200, {"checklist": {"id": CID.upper(), "items": [{**item, "id": IID.upper()}]}}))
    fake_api.on("GET", "/task/86abc1xyz", _task_with_checklist([item]))
    out = json.loads(server.create_checklist("86abc1xyz", "Plan", ["a"]))
    assert out["checklist_id"] == CID and out["item_ids"] == [IID]
    assert out["verified"] is True


# ClickUp could return ids in another case than the caller typed: every comparison ignores case.

def _upper_task(items):
    return (200, {"id": "86abc1xyz", "checklists": [
        {"id": CID.upper(), "name": "Plan", "items": [{**i, "id": i["id"].upper()} for i in items]}]})


def test_checklist_found_when_read_back_id_is_uppercase(fake_api):
    reads = iter([_upper_task([]), (200, {"id": "86abc1xyz", "checklists": []})])
    fake_api.on("GET", "/task/86abc1xyz", lambda params, body: next(reads))
    fake_api.on("DELETE", f"/checklist/{CID}", (200, {}))
    out = json.loads(server.delete_checklist(CID, task_id="86abc1xyz"))
    assert out["verified"] is True


def test_item_found_on_task_when_read_back_id_is_uppercase(fake_api):
    item = {"id": IID, "name": "a", "resolved": False, "orderindex": 0}
    reads = iter([_upper_task([item]), _task_with_checklist([])])
    fake_api.on("GET", "/task/86abc1xyz", lambda params, body: next(reads))
    fake_api.on("DELETE", f"/checklist/{CID}/checklist_item/{IID}", (200, {}))
    out = json.loads(server.delete_checklist_item(CID, IID, task_id="86abc1xyz"))
    assert out["verified"] is True


def test_update_matches_uppercase_read_back_item(fake_api):
    item = {"id": IID, "name": "a", "resolved": False, "orderindex": 0}
    reads = iter([_upper_task([item]), _upper_task([{**item, "resolved": True}])])
    fake_api.on("GET", "/task/86abc1xyz", lambda params, body: next(reads))
    fake_api.on("PUT", f"/checklist/{CID}/checklist_item/{IID}", (200, {}))
    out = json.loads(server.update_checklist_item(CID, IID, resolved=True, task_id="86abc1xyz"))
    assert out["verified"] is True


def test_create_matches_uppercase_read_back_items(fake_api):
    item = {"id": IID, "name": "a", "resolved": False, "orderindex": 0}
    fake_api.on("POST", "/task/86abc1xyz/checklist",
                (200, {"checklist": {"id": CID, "name": "Plan", "items": []}}))
    fake_api.on("POST", f"/checklist/{CID}/checklist_item",
                (200, {"checklist": {"id": CID, "items": [item]}}))
    fake_api.on("GET", "/task/86abc1xyz", _upper_task([item]))
    out = json.loads(server.create_checklist("86abc1xyz", "Plan", ["a"]))
    assert out["verified"] is True


def test_create_ignores_id_case_changes_between_responses(fake_api):
    old = {"id": IID.upper(), "name": "a", "resolved": False, "orderindex": 0}
    new_id = "cccccccc-1111-2222-3333-444444444444"
    responses = iter([
        (200, {"checklist": {"id": CID, "items": [old]}}),
        (200, {"checklist": {"id": CID, "items": [{"id": new_id, "name": "a", "orderindex": 1},
                                                  {**old, "id": IID}]}}),
    ])
    fake_api.on("POST", "/task/86abc1xyz/checklist",
                (200, {"checklist": {"id": CID, "name": "Plan", "items": []}}))
    fake_api.on("POST", f"/checklist/{CID}/checklist_item", lambda params, body: next(responses))
    fake_api.on("GET", "/task/86abc1xyz", _task_with_checklist(
        [{"id": IID, "name": "a", "orderindex": 0}, {"id": new_id, "name": "a", "orderindex": 1}]))
    out = json.loads(server.create_checklist("86abc1xyz", "Plan", ["a", "a"]))
    assert out["item_ids"] == [IID, new_id]
