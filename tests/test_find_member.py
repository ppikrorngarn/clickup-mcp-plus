"""Offline tests for find_member. No network: server._api is replaced with a fake."""

import json

import pytest

import server
from clickup_mcp_plus import core, members

TEAM_ID = "1000001"

MEMBERS = [
    {"id": 101, "username": "Alexandra Nakamura", "email": "alex.n@example.com", "initials": "AN"},
    {"id": 102, "username": "Jo Bloggs", "email": "jbloggs@example.com", "initials": "JB"},
    {"id": 103, "username": "Kittipong Wongsakul", "email": "kp@example.com", "initials": "KW"},
    {"id": 104, "username": "Jonathan Alexander", "email": "jon@example.com", "initials": "JA"},
    {"id": 105, "username": "Zoë Martin", "email": "zoe.martin@example.com", "initials": "ZM"},
]


@pytest.fixture
def members_api(monkeypatch):
    calls = []

    def _api(method, path, params=None, body=None):
        calls.append((method, path))
        assert method == "GET" and path == "/team"
        return 200, {"teams": [
            {"id": "999", "members": [{"user": {"id": 1, "username": "Other Workspace"}}]},
            {"id": TEAM_ID, "members": [{"user": m} for m in MEMBERS]},
        ]}

    monkeypatch.setattr(core, "_api", _api)
    monkeypatch.setenv("CLICKUP_TEAM_ID", TEAM_ID)
    monkeypatch.setattr(core, "_team_id_cache", None)
    return calls


def _find(query, limit=5):
    return json.loads(server.find_member(query, limit))


def test_exact_username_ranks_first(members_api):
    out = _find("jo bloggs")
    assert out["matches"][0]["id"] == 102
    assert out["matches"][0]["match"] == "exact: username"


def test_nickname_matches_email_local_part(members_api):
    out = _find("KP")
    assert out["matches"][0]["id"] == 103
    assert out["matches"][0]["match"] == "exact: email local part"


def test_exact_name_token_beats_prefix(members_api):
    # "jo" is a whole name token of 102 and only a prefix of 104.
    out = _find("Jo")
    assert [m["id"] for m in out["matches"][:2]] == [102, 104]
    assert out["matches"][0]["match"] == "exact: name token"
    assert out["matches"][1]["match"] == "prefix: username"


def test_token_prefix(members_api):
    out = _find("naka")
    assert out["matches"][0]["id"] == 101
    assert out["matches"][0]["match"] == "token_prefix: name token"


def test_prefix_beats_token_prefix(members_api):
    # "alexan" is a username prefix of 101 and only a token prefix of 104.
    out = _find("alexan")
    assert [m["id"] for m in out["matches"]] == [101, 104]
    assert out["matches"][0]["match"] == "prefix: username"
    assert out["matches"][1]["match"] == "token_prefix: name token"


def test_email_token_is_exact(members_api):
    # "alex" is a whole token of 101's email local part (alex.n).
    out = _find("alex")
    assert out["matches"][0]["id"] == 101
    assert out["matches"][0]["match"] == "exact: email token"


def test_initials(members_api):
    out = _find("kw")
    assert out["matches"][0]["id"] == 103
    assert out["matches"][0]["match"] == "initials: initials"


def test_substring(members_api):
    out = _find("sakul")
    assert out["matches"][0]["id"] == 103
    assert out["matches"][0]["match"] == "substring: username"


def test_accent_insensitive(members_api):
    out = _find("zoe")
    assert out["matches"][0]["id"] == 105
    assert out["matches"][0]["match"] == "exact: name token"


def test_result_shape_and_limit(members_api):
    out = _find("a", limit=2)
    assert len(out["matches"]) == 2
    assert out["total_matches"] >= 2
    assert set(out["matches"][0]) == {"id", "username", "email", "initials", "match"}


def test_only_configured_workspace(members_api):
    assert _find("other workspace")["matches"] == []


def test_no_match(members_api):
    out = _find("nobody-here")
    assert out["matches"] == [] and out["total_matches"] == 0


@pytest.mark.parametrize("query", ["", "   ", None])
def test_blank_query_is_error(members_api, query):
    out = json.loads(server.find_member(query))
    assert "error" in out
    assert members_api == []


@pytest.mark.parametrize("limit", [0, 51, -1, "3", True])
def test_bad_limit_is_error(members_api, limit):
    assert "error" in json.loads(server.find_member("jo", limit))


def test_member_list_is_cached(members_api, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(members.time, "monotonic", lambda: clock[0])
    _find("jo")
    _find("kp")
    assert len(members_api) == 1
    clock[0] += members.MEMBER_CACHE_TTL + 1
    _find("jo")
    assert len(members_api) == 2


def test_api_error_is_reported(monkeypatch):
    monkeypatch.setattr(core, "_api", lambda *a, **k: (401, {"err": "Token invalid", "ECODE": "OAUTH_025"}))
    monkeypatch.setenv("CLICKUP_TEAM_ID", TEAM_ID)
    monkeypatch.setattr(core, "_team_id_cache", None)
    out = json.loads(server.find_member("jo"))
    assert out == {"error": "OAUTH_025", "status": 401, "detail": "Token invalid"}


def test_unknown_workspace_is_reported(members_api, monkeypatch):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "424242")
    monkeypatch.setattr(core, "_team_id_cache", None)
    assert "not visible" in json.loads(server.find_member("jo"))["error"]


EMAIL_MEMBERS = [
    {"user": {"id": 201, "username": "Quinn", "email": "rivers.q@example.com", "initials": ""}},
    {"user": {"id": 202, "username": "Morgan", "email": "dev.tanaka@example.com", "initials": ""}},
    {"user": {"id": 203, "username": "Robin", "email": "xyzzyplugh@example.com", "initials": ""}},
    {"user": {"id": None, "username": "Deactivated", "email": "gone@example.com"}},
    {"user": None},
]


def _email_team(fake_api, monkeypatch):
    monkeypatch.setenv("CLICKUP_TEAM_ID", TEAM_ID)
    fake_api.on("GET", "/team", (200, {"teams": [{"id": TEAM_ID, "members": EMAIL_MEMBERS}]}))


def test_email_local_part_prefix(fake_api, monkeypatch):
    _email_team(fake_api, monkeypatch)
    first = _find("riv")["matches"][0]
    assert first["id"] == 201 and first["match"] == "prefix: email local part"


def test_email_token_prefix(fake_api, monkeypatch):
    _email_team(fake_api, monkeypatch)
    first = _find("tana")["matches"][0]
    assert first["id"] == 202 and first["match"] == "token_prefix: email token"


def test_email_substring(fake_api, monkeypatch):
    _email_team(fake_api, monkeypatch)
    first = _find("zzyplu")["matches"][0]
    assert first["id"] == 203 and first["match"] == "substring: email local part"


def test_members_without_id_are_skipped(fake_api, monkeypatch):
    _email_team(fake_api, monkeypatch)
    assert _find("gone")["matches"] == []


def test_full_email_matches_only_that_member(members_api):
    out = _find("KP@Example.com")
    assert [m["id"] for m in out["matches"]] == [103]
    assert out["matches"][0]["match"] == "exact: email"
    assert _find("kp@other.example")["matches"] == []


def test_single_workspace_found_with_one_request(fake_api):
    fake_api.on("GET", "/team", (200, {"teams": [{"id": TEAM_ID, "members": EMAIL_MEMBERS}]}))
    assert _find("quinn")["matches"][0]["id"] == 201
    assert fake_api.methods() == ["GET"]
    assert core._team_id_cache == TEAM_ID


def test_several_workspaces_need_team_id(fake_api):
    fake_api.on("GET", "/team", (200, {"teams": [{"id": "1", "members": []}, {"id": "2", "members": []}]}))
    error = _find("quinn")["error"]
    assert "set CLICKUP_TEAM_ID" in error and "sees 2 workspaces" in error
    assert members._member_cache == {}


def test_find_member_is_registered():
    import asyncio
    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert "find_member" in names


def test_username_with_at_sign_still_matches(fake_api, monkeypatch):
    monkeypatch.setenv("CLICKUP_TEAM_ID", TEAM_ID)
    fake_api.on("GET", "/team", (200, {"teams": [{"id": TEAM_ID, "members": [
        {"user": {"id": 301, "username": "ops@night", "email": "ops@example.com"}}]}]}))
    assert _find("Ops@Night")["matches"][0]["match"] == "exact: username"
