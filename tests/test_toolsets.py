"""Offline tests for CLICKUP_TOOLSETS: which tools the server registers."""

import asyncio
import importlib

import pytest
from mcp.server.fastmcp import FastMCP

import server
from clickup_mcp_plus import core, toolsets

POINTS = {"get_sprint_points", "set_sprint_points", "set_sprint_points_bulk"}
GROUPS = {
    "points": POINTS,
    "checklists": {"get_checklists", "create_checklist", "update_checklist_item",
                   "delete_checklist_item", "delete_checklist"},
    "members": {"find_member"},
    "fields": {"get_custom_fields", "clear_custom_field", "set_custom_field"},
    "lists": {"get_task_lists"},
    "attachments": {"upload_attachment"},
    "dates": {"set_task_dates"},
    "comments": {"create_task_comment"},
}


def _all_toolset_tools() -> set[str]:
    return {fn.__name__ for fns in server._TOOLSETS.values() for fn in fns}


def _tool_names(srv: FastMCP) -> set[str]:
    return {t.name for t in asyncio.run(srv.list_tools())}


def _reload(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CLICKUP_TOOLSETS", raising=False)
    else:
        monkeypatch.setenv("CLICKUP_TOOLSETS", value)
    return importlib.reload(server)


@pytest.fixture(autouse=True)
def _restore_module(monkeypatch):
    yield
    # Undo patches before reloading: the re-exports would otherwise capture a patched helper.
    monkeypatch.undo()
    monkeypatch.delenv("CLICKUP_TOOLSETS", raising=False)
    importlib.reload(server)


def test_every_group_has_exactly_its_tools():
    assert {group: {fn.__name__ for fn in fns} for group, fns in server._TOOLSETS.items()} == GROUPS


def test_no_duplicate_toolset_entries():
    for fns in server._TOOLSETS.values():
        names = [fn.__name__ for fn in fns]
        assert len(names) == len(set(names)), f"duplicate @toolset entries: {names}"


def test_redecorating_a_tool_replaces_instead_of_duplicating():
    fn = server._TOOLSETS["points"][0]
    toolsets.toolset("points")(fn)
    names = [f.__name__ for f in server._TOOLSETS["points"]]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("value", [None, "", "all", "ALL"])
def test_default_and_all_register_every_group(monkeypatch, capsys, value):
    mod = _reload(monkeypatch, value)
    assert _tool_names(mod.mcp) == _all_toolset_tools()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("value", ["points", " points , points ", "POINTS"])
def test_one_group_registers_only_its_tools(monkeypatch, capsys, value):
    mod = _reload(monkeypatch, value)
    assert _tool_names(mod.mcp) == POINTS
    assert capsys.readouterr().err == ""


def test_every_tool_belongs_to_a_toolset(monkeypatch):
    """A tool added with @mcp.tool() instead of @toolset(...) would ignore CLICKUP_TOOLSETS."""
    mod = _reload(monkeypatch, "none-such")
    assert _tool_names(mod.mcp) == set()


def test_every_toolset_tool_is_registered(monkeypatch):
    """Catches a @toolset tool that is not registered when all groups are enabled."""
    mod = _reload(monkeypatch, "all")
    assert _tool_names(mod.mcp) == _all_toolset_tools()


def test_unknown_group_registers_nothing_and_warns(monkeypatch, capsys):
    mod = _reload(monkeypatch, "none-such")
    assert _tool_names(mod.mcp) == set()
    captured = capsys.readouterr()
    assert "none-such" in captured.err
    assert captured.out == ""


def test_unknown_group_next_to_all_still_warns(monkeypatch, capsys):
    mod = _reload(monkeypatch, " all , bogus ")
    assert _tool_names(mod.mcp) == _all_toolset_tools()
    assert "bogus" in capsys.readouterr().err


def test_tools_register_in_source_order(monkeypatch):
    mod = _reload(monkeypatch, "all")
    assert [t.name for t in asyncio.run(mod.mcp.list_tools())] == [
        "set_sprint_points", "get_sprint_points", "set_sprint_points_bulk",
        "get_checklists", "create_checklist", "update_checklist_item", "delete_checklist_item",
        "delete_checklist", "find_member", "get_custom_fields", "clear_custom_field",
        "set_custom_field", "get_task_lists", "upload_attachment", "set_task_dates", "create_task_comment",
    ]


def test_unknown_group_is_ignored_next_to_known_one(monkeypatch, capsys):
    mod = _reload(monkeypatch, "points,none-such")
    assert _tool_names(mod.mcp) == POINTS
    assert "none-such" in capsys.readouterr().err


def test_two_groups_register_both(monkeypatch):
    mod = _reload(monkeypatch, "members, fields")
    assert _tool_names(mod.mcp) == GROUPS["members"] | GROUPS["fields"]


def test_register_toolsets_on_fresh_server():
    srv = FastMCP("t")
    assert set(server._register_toolsets(srv, "points")) == POINTS
    assert _tool_names(srv) == POINTS


def test_default_subset_is_configurable(monkeypatch):
    monkeypatch.setattr(toolsets, "DEFAULT_TOOLSETS", ("none-such",))
    srv = FastMCP("t")
    assert server._register_toolsets(srv, None) == []


def test_registered_tool_still_calls_api(monkeypatch):
    calls = []

    def fake_api(method, path, params=None, body=None):
        calls.append((method, path))
        return 200, {"id": "86abc1xyz", "points": 3, "status": {"status": "open"}}

    monkeypatch.setattr(core, "_api", fake_api)
    srv = FastMCP("t")
    server._register_toolsets(srv, "points")
    result = asyncio.run(srv.call_tool("get_sprint_points", {"task_id": "86abc1xyz"}))
    text = str(result)
    assert '"points": 3.0' in text
    assert calls == [("GET", "/task/86abc1xyz")]
