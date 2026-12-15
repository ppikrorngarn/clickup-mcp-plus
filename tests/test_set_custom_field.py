"""Offline tests for set_custom_field. No network."""

import asyncio
import json

import pytest

import server
from clickup_mcp_plus import core

DD = "11111111-2222-3333-4444-555555555555"
LB = "22222222-3333-4444-5555-666666666666"
TX = "33333333-4444-5555-6666-777777777777"
NUM = "44444444-5555-6666-7777-888888888888"
CB = "55555555-6666-7777-8888-999999999999"
US = "66666666-7777-8888-9999-000000000000"
CUR = "77777777-8888-9999-0000-111111111111"
EM = "88888888-9999-0000-1111-222222222222"
TRICK = "99999999-0000-1111-2222-333333333333"
PATH = "/task/ABC-123"
Q = {"custom_task_ids": "true", "team_id": "123"}


def task(dd=None, lb=None, tx=None, num=None, cb=None):
    def v(x):
        return {} if x is None else {"value": x}
    return {"id": "86abc1xyz", "custom_id": "ABC-123", "custom_fields": [
        {"id": DD, "name": "Severity", "type": "drop_down", **v(dd), "type_config": {"options": [
            {"id": "opt-a", "name": "Low", "orderindex": 0},
            {"id": "opt-b", "name": "High", "orderindex": 1},
            {"id": "opt-c", "name": "dup", "orderindex": 2},
            {"id": "opt-d", "name": "Dup", "orderindex": 3}]}},
        {"id": LB, "name": "Team", "type": "labels", **v(lb), "type_config": {"options": [
            {"id": "lab-1", "label": "Core Team", "orderindex": 0},
            {"id": "lab-2", "label": "Growth Hacking", "orderindex": 1}]}},
        {"id": TX, "name": "Proposed Sprint", "type": "short_text", **v(tx)},
        {"id": NUM, "name": "PR > IP", "type": "number", **v(num)},
        {"id": CB, "name": "Hotfix overdue", "type": "checkbox", **v(cb)},
        {"id": US, "name": "Owner", "type": "users"},
        {"id": CUR, "name": "Budget", "type": "currency"},
        {"id": EM, "name": "Contact", "type": "email"},
        {"id": TRICK, "name": "Tricky", "type": "drop_down", "type_config": {"options": [
            {"id": "opt-x", "name": "opt-y", "orderindex": 0},
            {"id": "opt-y", "name": "Other", "orderindex": 1},
            {"id": "opt-z", "name": "🚀 Ship it", "orderindex": 2}]}},
    ]}


@pytest.fixture
def api(monkeypatch):
    calls, responses = [], []

    def _api(method, path, params=None, body=None, **kw):
        calls.append((method, path, params, body))
        return responses.pop(0)

    monkeypatch.setattr(core, "_api", _api)
    monkeypatch.setattr(core, "_team_id", lambda: "123")
    return calls, responses


def run(*args):
    return json.loads(server.set_custom_field("ABC-123", *args))


@pytest.mark.parametrize("field,value,sent,after", [
    (DD, "high", "opt-b", task(dd=1)),                       # name, case-insensitive; reads back as orderindex
    (DD, "OPT-A", "opt-a", task(dd="opt-a")),                # id
    (LB, ["core team", "lab-2"], ["lab-1", "lab-2"], task(lb=["lab-1", "lab-2"])),
    (LB, "Growth Hacking", ["lab-2"], task(lb=[{"id": "lab-2"}])),
    (TX, "Sprint 56", "Sprint 56", task(tx="Sprint 56")),
    (NUM, 3, 3, task(num="3")),                              # numbers read back as strings
    (NUM, 2.5, 2.5, task(num="2.5")),
    (CB, True, True, task(cb="true")),
])
def test_sets_reads_back_and_verifies(api, field, value, sent, after):
    calls, responses = api
    responses += [(200, task()), (200, {}), (200, after)]
    out = run(field, value)
    assert calls[1] == ("POST", f"{PATH}/field/{field}", Q, {"value": sent})
    assert [c[0] for c in calls] == ["GET", "POST", "GET"]
    assert out["ok"] is True and out["verified"] is True


def test_dropdown_result_has_previous_and_new_option(api):
    calls, responses = api
    responses += [(200, task(dd=0)), (200, {}), (200, task(dd=1))]
    out = run(DD, "High")
    assert out["previous_option"] == {"id": "opt-a", "name": "Low"}
    assert out["option"] == {"id": "opt-b", "name": "High"}


@pytest.mark.parametrize("field,value,after", [
    (DD, "High", task(dd=0)),
    (LB, ["Core Team"], task(lb=["lab-1", "lab-2"])),
    (NUM, 3, task(num="4")),
    (TX, "a", task(tx="b")),
    (CB, True, task()),
])
def test_value_not_stored_is_not_verified(api, field, value, after):
    calls, responses = api
    responses += [(200, task()), (200, {}), (200, after)]
    out = run(field, value)
    assert out["ok"] is True and out["verified"] is False


@pytest.mark.parametrize("before,field,value", [
    (task(dd=1), DD, "high"),
    (task(lb=["lab-2", "lab-1"]), LB, ["Core Team", "Growth Hacking"]),
    (task(num="3"), NUM, 3),
    (task(cb="true"), CB, True),
    (task(), CB, False),
    (task(tx="x"), TX, "x"),
])
def test_unchanged_value_sends_nothing(api, before, field, value):
    calls, responses = api
    responses.append((200, before))
    out = run(field, value)
    assert len(calls) == 1 and out["verified"] is True and "nothing sent" in out["detail"]


@pytest.mark.parametrize("field,value,needle", [
    (DD, "Medium", "not an option"),
    (DD, "dup", "matches 2 options"),
    (DD, 1, "option name or id"),
    (DD, " ", "option name or id"),
    (LB, [], "list of option names"),
    (LB, ["Core Team", "Nope"], "not an option"),
    (LB, [1], "list of option names"),
    (TX, "", "non-empty string"),
    (TX, 5, "non-empty string"),
    (NUM, "3", "must be a number"),
    (NUM, True, "must be a number"),
    (NUM, float("nan"), "must be a number"),
    (CB, 1, "true or false"),
    (CB, "true", "true or false"),
    (US, "60712440", "does not handle 'users'"),
])
def test_bad_values_write_nothing(api, field, value, needle):
    calls, responses = api
    responses.append((200, task()))
    out = run(field, value)
    assert needle in out["error"] and len(calls) == 1


def test_field_not_on_task_writes_nothing(api):
    calls, responses = api
    responses.append((200, task()))
    out = run("99999999-2222-3333-4444-555555555555", "x")
    assert out["error"] == "field_not_on_task" and len(calls) == 1


@pytest.mark.parametrize("bad", ["", "abc", "1111-2222"])
def test_bad_field_id_calls_nothing(api, bad):
    calls, _ = api
    assert "uuid" in run(bad, "x")["error"] and calls == []


def test_uppercase_field_id_is_accepted(api):
    calls, responses = api
    responses += [(200, task()), (200, {}), (200, task(tx="y"))]
    assert run(TX.upper(), "y")["verified"] is True
    assert calls[1][1] == f"{PATH}/field/{TX}"


def test_write_error_skips_read_back(api):
    calls, responses = api
    responses += [(200, task()), (400, {"err": "Value is not valid", "ECODE": "FIELD_009"})]
    out = run(TX, "y")
    assert out["error"] == "FIELD_009" and len(calls) == 2


def test_first_read_error_writes_nothing(api):
    calls, responses = api
    responses.append((404, {"err": "Task not found", "ECODE": "ITEM_013"}))
    assert run(TX, "y")["error"] == "ITEM_013" and len(calls) == 1


def test_read_back_error_and_missing_field(api):
    calls, responses = api
    responses += [(200, task()), (200, {}), (500, {"err": "boom"})]
    out = run(TX, "y")
    assert out["ok"] is True and "read_back_error" in out and "verified" not in out
    responses += [(200, task()), (200, {}), (200, {"id": "86abc1xyz", "custom_fields": []})]
    out = run(TX, "y")
    assert out["verified"] is False and "not found" in out["detail"]


def test_get_custom_fields_lists_label_options(api):
    calls, responses = api
    responses.append((200, task()))
    fields = {f["id"]: f for f in json.loads(server.get_custom_fields("ABC-123"))["custom_fields"]}
    assert fields[LB]["options"] == [{"id": "lab-1", "name": "Core Team"},
                                     {"id": "lab-2", "name": "Growth Hacking"}]
    assert "selected" not in fields[LB]


@pytest.mark.parametrize("value,expected", [(True, True), (3, 3), (2.5, 2.5), ("3", "3"),
                                            (["a", "b"], ["a", "b"])])
def test_mcp_boundary_keeps_value_types(monkeypatch, value, expected):
    captured = {}

    def spy(task_id, field_id, value):
        captured["v"] = value
        return json.dumps({"error": "stop"})

    tool = server.mcp._tool_manager.get_tool("set_custom_field")
    monkeypatch.setattr(tool, "fn", spy)
    asyncio.run(server.mcp.call_tool("set_custom_field",
                                     {"task_id": "ABC-123", "field_id": DD, "value": value}))
    assert captured["v"] == expected and type(captured["v"]) is type(expected)


def test_huge_int_is_a_clean_number_and_compares_exactly(api):
    calls, responses = api
    huge = 10 ** 400
    responses += [(200, task()), (200, {}), (200, task(num=str(huge)))]
    assert run(NUM, huge)["verified"] is True
    # 2**53 + 1 must not compare equal to 2**53 (float rounding would skip a needed write)
    responses += [(200, task(num="9007199254740993")), (200, {}), (200, task(num="9007199254740992"))]
    out = run(NUM, 9007199254740992)
    assert len(calls) == 6 and out["verified"] is True
    responses.append((200, task(num="7.00")))
    assert "nothing sent" in run(NUM, 7)["detail"]


@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
def test_infinite_number_is_refused(api, value):
    calls, responses = api
    responses.append((200, task()))
    assert "must be a number" in run(NUM, value)["error"]


def test_currency_is_refused(api):
    calls, responses = api
    responses.append((200, task()))
    assert "does not handle 'currency'" in run(CUR, 5)["error"] and len(calls) == 1


@pytest.mark.parametrize("got,sent,same", [("true", True, True), ("1", True, True), (1, True, True),
                                           ("0", False, True), ("false", False, True),
                                           ("0", True, False), ("true", False, False)])
def test_checkbox_read_back_shapes(api, got, sent, same):
    calls, responses = api
    responses += [(200, task(cb=got)), (200, {}), (200, task(cb=str(sent).lower()))]
    out = run(CB, sent)
    assert ("nothing sent" in out.get("detail", "")) is same
    assert len(calls) == (1 if same else 3) and out["verified"] is True


def test_dropdown_orderindex_as_digit_string(api):
    calls, responses = api
    responses += [(200, task()), (200, {}), (200, task(dd="1"))]
    out = run(DD, "High")
    assert out["verified"] is True and out["option"] == {"id": "opt-b", "name": "High"}


@pytest.mark.parametrize("value,sent", [("opt-y", "opt-y"),            # an id wins over a name
                                        ("  other  ", "opt-y"),         # names are trimmed
                                        ("🚀 ship IT", "opt-z")])        # unicode, case-insensitive
def test_option_matching_rules(api, value, sent):
    calls, responses = api
    responses += [(200, task()), (500, {"err": "stop"})]
    run(TRICK, value)
    assert calls[1][3] == {"value": sent}


def test_duplicate_labels_are_sent_once(api):
    calls, responses = api
    responses += [(200, task()), (200, {}), (200, task(lb=["lab-1"]))]
    out = run(LB, ["Core Team", "lab-1", "core team"])
    assert calls[1][3] == {"value": ["lab-1"]} and out["verified"] is True


def test_server_side_validation_error_comes_back_as_json(api):
    calls, responses = api
    responses += [(200, task()), (400, {"err": "Value is not a valid email", "ECODE": "FIELD_016"})]
    out = run(EM, "not-an-email")
    assert out["error"] == "FIELD_016" and out["detail"] == "Value is not a valid email"


def test_unicode_stays_readable_in_errors_and_results(api):
    calls, responses = api
    responses.append((404, {"err": "Tâche introuvable 🚀", "ECODE": "ITEM_013"}))
    raw = server.set_custom_field("ABC-123", TX, "x")
    assert "Tâche introuvable 🚀" in raw
    responses += [(200, task()), (200, {}), (200, task(tx="Sprint 🚀"))]
    assert "Sprint 🚀" in server.set_custom_field("ABC-123", TX, "Sprint 🚀")


@pytest.mark.parametrize("value", [[1], {"a": 1}, None, 10 ** 400])
def test_mcp_boundary_rejects_or_passes_cleanly(monkeypatch, value):
    captured = {}

    def spy(task_id, field_id, value):
        captured["v"] = value
        return json.dumps({"ok": True})

    tool = server.mcp._tool_manager.get_tool("set_custom_field")
    monkeypatch.setattr(tool, "fn", spy)
    try:
        asyncio.run(server.mcp.call_tool("set_custom_field",
                                         {"task_id": "ABC-123", "field_id": DD, "value": value}))
    except Exception as exc:  # FastMCP refuses invalid types before the tool runs
        assert "validation" in str(exc).lower() and "v" not in captured
    else:
        assert captured["v"] == value and isinstance(value, int)
