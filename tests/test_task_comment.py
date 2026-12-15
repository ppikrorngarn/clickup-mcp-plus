"""Offline tests for create_task_comment. No network."""

import asyncio
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import server
from clickup_mcp_plus import core, members as members_mod, comments

PATH = "/task/86abc1xyz/comment"
NAMES = {1: "One", 2: "Two", 3: "Three", 42: "Minh"}


@pytest.fixture(autouse=True)
def members(monkeypatch):
    calls = []

    def _members():
        calls.append(1)
        return [{"id": i, "username": n, "email": "", "initials": ""} for i, n in NAMES.items()]

    monkeypatch.setattr(members_mod, "_workspace_members", _members)
    return calls


def stored(text_blocks, cid="901"):
    return {"comments": [{"id": "900", "comment": [{"text": "older"}]},
                         {"id": cid, "comment_text": "stored text", "comment": text_blocks}]}


def test_mentions_become_tag_blocks_and_are_verified(fake_api):
    fake_api.on("POST", PATH, (200, {"id": 901, "hist_id": "h", "date": 1}))
    fake_api.on("GET", PATH, (200, stored([{"text": "Ready, "},
                                           {"type": "tag", "user": {"id": 42, "username": "Minh"}}])))
    out = json.loads(server.create_task_comment("86abc1xyz", "Ready, <@42> please check"))
    assert out == {"ok": True, "comment_id": "901", "mentions": [42], "text": "stored text",
                   "verified": True}
    post = fake_api.calls[0]
    assert post[3] == {"comment": [{"text": "Ready, "},
                                   {"type": "tag", "user": {"id": "42", "username": "Minh"}},
                                   {"text": " please check"}], "notify_all": False}


def tag(i):
    return {"type": "tag", "user": {"id": str(i), "username": NAMES[i]}}


def test_plain_text_and_several_mentions():
    assert comments._comment_blocks("hi", NAMES) == ([{"text": "hi"}], [])
    blocks, ids = comments._comment_blocks("<@1><@2> and\n<@3>", NAMES)
    assert ids == [1, 2, 3]
    assert blocks == [tag(1), tag(2), {"text": " and\n"}, tag(3)]


def test_unknown_user_posts_nothing(fake_api):
    out = json.loads(server.create_task_comment("86abc1xyz", "hi <@42> and <@77>"))
    assert out["user_ids"] == [77] and "nothing was posted" in out["error"]
    assert fake_api.calls == []


def test_member_lookup_only_when_there_are_mentions(fake_api, members):
    fake_api.on("POST", PATH, (200, {"id": "901"}))
    fake_api.on("GET", PATH, (200, stored([{"text": "x"}])))
    server.create_task_comment("86abc1xyz", "x")
    assert members == []


def test_member_lookup_failure_posts_nothing(fake_api, monkeypatch):
    def fail():
        raise members_mod._ApiError(401, {"err": "Token invalid", "ECODE": "OAUTH_025"})

    monkeypatch.setattr(members_mod, "_workspace_members", fail)
    out = json.loads(server.create_task_comment("86abc1xyz", "hi <@42>"))
    assert out["error"] == "OAUTH_025" and fake_api.calls == []


def test_mention_not_stored_as_tag_is_not_verified(fake_api):
    fake_api.on("POST", PATH, (200, {"id": "901"}))
    fake_api.on("GET", PATH, (200, stored([{"text": "Ready, @42"}])))
    out = json.loads(server.create_task_comment("86abc1xyz", "Ready, <@42>"))
    assert out["verified"] is False and out["not_tagged"] == [42]


def test_comment_missing_from_read_back(fake_api):
    fake_api.on("POST", PATH, (200, {"id": "999"}))
    fake_api.on("GET", PATH, (200, stored([{"text": "x"}])))
    out = json.loads(server.create_task_comment("86abc1xyz", "x"))
    assert out["ok"] is True and out["verified"] is False


def test_read_back_failure_keeps_ok(fake_api):
    fake_api.on("POST", PATH, (200, {"id": "901"}))
    fake_api.on("GET", PATH, (0, {"error": "network", "detail": "reset"}))
    out = json.loads(server.create_task_comment("86abc1xyz", "x"))
    assert out["ok"] is True and "verified" not in out and out["read_back_error"]["status"] == 0


def test_no_comment_id(fake_api):
    fake_api.on("POST", PATH, (200, {}))
    out = json.loads(server.create_task_comment("86abc1xyz", "x"))
    assert out["verified"] is False and out["comment_id"] is None


def test_post_error_is_reported(fake_api):
    fake_api.on("POST", PATH, (403, {"err": "No access", "ECODE": "ACCESS_083"}))
    assert json.loads(server.create_task_comment("86abc1xyz", "x")) == {
        "error": "ACCESS_083", "status": 403, "detail": "No access"}


def test_custom_id_and_notify_all(monkeypatch, fake_api):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    fake_api.on("POST", "/task/ABC-1/comment", (200, {"id": "901"}))
    fake_api.on("GET", "/task/ABC-1/comment", (200, stored([{"text": "x"}])))
    server.create_task_comment("abc-1", "x", notify_all=True)
    assert fake_api.calls[0][2] == {"custom_task_ids": "true", "team_id": "123"}
    assert fake_api.calls[0][3]["notify_all"] is True


@pytest.mark.parametrize("text, message", [
    ("", "non-empty"), ("   ", "non-empty"), (None, "non-empty"),
    ("hi <@abc>", "numeric user id"), ("hi <@>", "numeric user id"), ("<@ 42>", "numeric user id"),
    ("x" * 10_001, "longer than"),
])
def test_invalid_text_posts_nothing(fake_api, text, message):
    assert message in json.loads(server.create_task_comment("86abc1xyz", text))["error"]
    assert fake_api.calls == []


def test_non_ascii_text_is_not_escaped(fake_api):
    fake_api.on("POST", PATH, (200, {"id": "901"}))
    fake_api.on("GET", PATH, (200, {"comments": [{"id": "901", "comment_text": "สวัสดี",
                                                   "comment": [{"text": "สวัสดี"}]}]}))
    assert "สวัสดี" in server.create_task_comment("86abc1xyz", "สวัสดี")


def test_notify_all_must_be_boolean(monkeypatch):
    monkeypatch.setattr(core, "_api", lambda *a, **k: pytest.fail("must not call the API"))
    with pytest.raises(ToolError):
        asyncio.run(server.mcp.call_tool("create_task_comment", {
            "task_id": "86abc1xyz", "text": "x", "notify_all": "yes"}))


def resolved(i, name=None):
    return {"type": "tag", "user": {"id": i, "username": name or NAMES[i]}, "text": f"@{NAMES[i]}"}


@pytest.mark.parametrize("blocks", [
    [{"type": "tag"}],                                              # documented int-id shape
    [{"type": "user_mention", "user": {"id": 42, "username": "Minh"}}],  # connector shape
    [{"type": "tag", "user": "42"}],                                # user not an object
    [resolved(42, "Someone Else")],                                 # resolved to another name
])
def test_badly_stored_mentions_are_not_verified(fake_api, blocks):
    fake_api.on("POST", PATH, (200, {"id": "901"}))
    fake_api.on("GET", PATH, (200, stored(blocks)))
    out = json.loads(server.create_task_comment("86abc1xyz", "hi <@42>"))
    assert out["ok"] is True and out["verified"] is False and out["not_tagged"] == [42]


def test_each_repeated_mention_must_resolve(fake_api):
    fake_api.on("POST", PATH, (200, {"id": "901"}))
    fake_api.on("GET", PATH, (200, stored([resolved(42), {"type": "tag"}])))
    out = json.loads(server.create_task_comment("86abc1xyz", "<@42> and again <@42>"))
    assert out["verified"] is False
    fake_api.on("GET", PATH, (200, stored([resolved(42), resolved(42)])))
    assert json.loads(server.create_task_comment("86abc1xyz", "<@42> and again <@42>"))["verified"]


@pytest.mark.parametrize("text", ["<@1234567890123456>", "<@١٢٣>", "<@４２>"])
def test_long_or_non_ascii_ids_are_refused(fake_api, text):
    assert "numeric user id" in json.loads(server.create_task_comment("86abc1xyz", text))["error"]
    assert fake_api.calls == []


def test_members_without_username_or_numeric_id_cannot_be_mentioned(monkeypatch, fake_api):
    monkeypatch.setattr(members_mod, "_workspace_members", lambda: [
        {"id": 5, "username": "", "email": "", "initials": ""},
        {"id": "x6", "username": "Six", "email": "", "initials": ""}])
    out = json.loads(server.create_task_comment("86abc1xyz", "<@5>"))
    assert out["user_ids"] == [5] and fake_api.calls == []


def test_unknown_id_refreshes_the_member_cache_once(monkeypatch, fake_api):
    lists = iter([[], [{"id": 42, "username": "Minh", "email": "", "initials": ""}]])
    calls = []

    def members():
        calls.append(1)
        return next(lists)

    monkeypatch.setattr(members_mod, "_workspace_members", members)
    members_mod._member_cache["t"] = (0, [])
    fake_api.on("POST", PATH, (200, {"id": "901"}))
    fake_api.on("GET", PATH, (200, stored([resolved(42)])))
    out = json.loads(server.create_task_comment("86abc1xyz", "<@42>"))
    assert out["verified"] is True and len(calls) == 2 and members_mod._member_cache == {}
