"""Offline tests for set_task_dates and its cascade guard. No network.

FakeClickUp keeps tasks on one list and, like "Reschedule dependencies", shifts every task that
waits on a changed task (directly or through a chain) by the same amount."""

import asyncio
import json
from datetime import date
from zoneinfo import ZoneInfo

import pytest
from mcp.server.fastmcp.exceptions import ToolError

import server
from clickup_mcp_plus import core

BKK = ZoneInfo("Asia/Bangkok")
DAY = 86_400_000


def ms(day):
    return server._day_ms(date.fromisoformat(day), BKK)


class FakeClickUp:
    def __init__(self, tasks, deps=(), cascade=True, page_size=100, send_last_page=True):
        # tasks: {id: (custom_id, start_day or None, due_day or None)}; deps: (waiter, waits_on)
        self.tasks = {tid: {"id": tid, "custom_id": cid, "list": {"id": "L1", "name": "List"},
                            "start_date": str(ms(s)) if s else None,
                            "due_date": str(ms(d)) if d else None}
                      for tid, (cid, s, d) in tasks.items()}
        self.deps = list(deps)
        self.cascade, self.page_size, self.send_last_page = cascade, page_size, send_last_page
        self.calls, self.fail_put = [], set()

    def waiters(self, tid):
        out, stack = [], [tid]
        while stack:
            cur = stack.pop()
            for waiter, on in self.deps:
                if on == cur and waiter not in out:
                    out.append(waiter)
                    stack.append(waiter)
        return out

    def __call__(self, method, path, params=None, body=None, **_):
        self.calls.append((method, path, params, body))
        if path == "/user":
            return 200, {"user": {"timezone": "Asia/Bangkok"}}
        if path == "/list/L1/task":
            page = int(params["page"])
            rows = list(self.tasks.values())[page * self.page_size:(page + 1) * self.page_size]
            out = [{**t, "dependencies": [{"task_id": w, "depends_on": o} for w, o in self.deps
                                          if t["id"] in (w, o)]} for t in rows]
            last = (page + 1) * self.page_size >= len(self.tasks)
            return 200, {"tasks": out, **({"last_page": last} if self.send_last_page else {})}
        tid = path.split("/")[2]
        tid = next((t["id"] for t in self.tasks.values() if tid in (t["id"], t["custom_id"])), tid)
        if tid not in self.tasks:
            return 404, {"err": "Task not found", "ECODE": "ITEM_015"}
        task = self.tasks[tid]
        if method == "GET":
            return 200, dict(task)
        if tid in self.fail_put:
            return 500, {"err": "boom", "ECODE": "X"}
        for flag in ("start_date_time", "due_date_time"):
            if flag in body:
                task[flag] = body[flag]
        for field in ("start_date", "due_date"):
            if field in body:
                old = task[field]
                new = None if body[field] is None else str(body[field])
                task[field] = new
                if self.cascade and old and new and old != new:
                    delta = int(new) - int(old)
                    for w in self.waiters(tid):
                        if self.tasks[w][field]:
                            self.tasks[w][field] = str(int(self.tasks[w][field]) + delta)
        return 200, dict(task)

    def day(self, tid, field):
        return server._ms_day(self.tasks[tid][field], BKK)


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(server.time, "sleep", sleeps.append)
    return sleeps


def install(monkeypatch, fake):
    monkeypatch.setattr(core, "_api", fake)
    return fake


A, B, C, X = "86aaaaaa1", "86bbbbbb2", "86cccccc3", "86xxxxxx9"
CHAIN = {A: ("ABC-1", "2026-12-01", "2026-12-05"), B: ("ABC-2", "2026-12-06", "2026-12-10"),
         C: ("ABC-3", "2026-12-11", "2026-12-15"), X: ("ABC-9", None, "2026-12-20")}
DEPS = [(B, A), (C, B)]  # B waits on A, C waits on B


def run(*args, **kw):
    return json.loads(server.set_task_dates(*args, **kw))


def test_date_is_stored_as_0400_in_the_user_timezone():
    assert ms("2026-12-09") == 1796763600000  # 2026-12-08T21:00Z
    assert server._ms_day(str(ms("2026-12-09")), BKK) == "2026-12-09"


def test_sets_due_date_with_no_dependents(monkeypatch, no_sleep):
    install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    out = run(X, due_date="2026-12-22")
    assert out["ok"] is True and out["verified"] is True and out["due_date"] == "2026-12-22"
    assert out["timezone"] == "Asia/Bangkok"
    assert out["guard"] == {"list_id": "L1", "tasks_checked": 4, "moved_by_cascade": [],
                            "restored": [], "still_moved": []}
    assert no_sleep == [server.CASCADE_SETTLE_SECONDS]  # gives ClickUp time to cascade


def test_cascade_is_restored_upstream_first(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    out = run(A, due_date="2026-12-08")
    assert fake.day(A, "due_date") == "2026-12-08" and out["verified"] is True
    moved = {m["task"]: m for m in out["guard"]["moved_by_cascade"]}
    assert set(moved) == {"ABC-2", "ABC-3"}
    assert moved["ABC-2"]["due"] == ["2026-12-10", "2026-12-13"]
    # Restoring B shifts C back too, so only B needs a write.
    assert out["guard"]["restored"] == ["ABC-2"] and out["guard"]["still_moved"] == []
    assert [fake.day(t, "due_date") for t in (B, C)] == ["2026-12-10", "2026-12-15"]
    assert [fake.day(t, "start_date") for t in (B, C)] == ["2026-12-06", "2026-12-11"]


def test_restore_without_cascade_in_the_restore_writes_each_task(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    real_call = fake.__call__

    def cascade_only_on_target(method, path, params=None, body=None, **kw):
        fake.cascade = path.startswith(f"/task/{A}")
        return real_call(method, path, params, body)

    monkeypatch.setattr(core, "_api", cascade_only_on_target)
    out = run(A, start_date="2026-12-02")
    assert out["guard"]["restored"] == ["ABC-2", "ABC-3"] and out["guard"]["still_moved"] == []


def test_failed_restore_is_reported(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    fake.fail_put = {B}
    out = run(A, due_date="2026-12-08")
    guard = out["guard"]
    assert "warning" in guard and {m["task"] for m in guard["still_moved"]} >= {"ABC-2"}


def test_without_guard_no_list_is_read(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    out = run(A, due_date="2026-12-08", restore_cascade=False)
    assert "guard" not in out and no_sleep == []
    assert not any(c[1] == "/list/L1/task" for c in fake.calls)
    assert fake.day(B, "due_date") == "2026-12-13"  # the cascade stays


def test_clear_a_date(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    out = run(X, due_date="")
    assert out["verified"] is True and out["due_date"] is None and fake.tasks[X]["due_date"] is None
    put = next(c for c in fake.calls if c[0] == "PUT")
    assert put[3] == {"due_date": None, "due_date_time": False}


def test_snapshot_failure_writes_nothing(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    real_call = fake.__call__
    monkeypatch.setattr(core, "_api", lambda m, p, params=None, body=None, **k: (
        (403, {"err": "No access", "ECODE": "ACCESS_1"}) if p == "/list/L1/task" else
        real_call(m, p, params, body)))
    out = run(A, due_date="2026-12-08")
    assert out["error"] == "guard_snapshot_failed" and out["note"] == "nothing was changed"
    assert not any(c[0] == "PUT" for c in fake.calls)


def test_list_is_read_page_by_page(monkeypatch, no_sleep):
    monkeypatch.setattr(server, "LIST_PAGE_SIZE", 3)
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS, page_size=3))
    out = run(A, due_date="2026-12-08")
    assert out["guard"]["tasks_checked"] == 4 and out["guard"]["still_moved"] == []
    pages = [c[2]["page"] for c in fake.calls if c[1] == "/list/L1/task"]
    assert pages[:2] == ["0", "1"]


def test_custom_id_write_uses_team_params(monkeypatch, no_sleep):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    run("abc-9", due_date="2026-12-22", restore_cascade=False)
    put = next(c for c in fake.calls if c[0] == "PUT")
    assert put[1:3] == ("/task/ABC-9", {"custom_task_ids": "true", "team_id": "123"})


@pytest.mark.parametrize("kw, message", [
    ({}, "give start_date"),
    ({"due_date": "2026-13-01"}, "not a real date"),
    ({"due_date": "12/09/2026"}, "YYYY-MM-DD"),
    ({"due_date": "tomorrow"}, "YYYY-MM-DD"),
    ({"start_date": "2026-12-10", "due_date": "2026-12-09"}, "after due_date"),
])
def test_invalid_input_writes_nothing(monkeypatch, no_sleep, kw, message):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    assert message in run(A, **kw)["error"]
    assert not any(c[0] == "PUT" for c in fake.calls)


def test_bad_timezone_falls_back_to_utc(monkeypatch):
    monkeypatch.setattr(core, "_api", lambda *a, **k: (200, {"user": {"timezone": "Mars/Base"}}))
    assert str(server._user_tz()) == "UTC"


def test_restore_cascade_must_be_a_boolean(monkeypatch):
    monkeypatch.setattr(core, "_api", lambda *a, **k: pytest.fail("must not call the API"))
    with pytest.raises(ToolError):
        asyncio.run(server.mcp.call_tool("set_task_dates", {
            "task_id": A, "due_date": "2026-12-08", "restore_cascade": "no"}))


def test_dst_zone_keeps_0400_local_on_both_sides_of_the_change():
    ny = ZoneInfo("America/New_York")
    for day in ("2026-03-07", "2026-03-09", "2026-11-01", "2026-11-02"):
        stamp = server._day_ms(date.fromisoformat(day), ny)
        local = server.datetime.fromtimestamp(stamp / 1000, ny)
        assert (local.date().isoformat(), local.hour) == (day, 4)


def test_restore_sends_only_moved_fields_with_their_time_flags(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    fake.tasks[B]["due_date_time"] = True
    run(A, due_date="2026-12-08")
    restore = next(c for c in fake.calls if c[0] == "PUT" and c[1] == f"/task/{B}")
    assert restore[3] == {"due_date": ms("2026-12-10"), "due_date_time": True}


def test_pages_continue_when_last_page_is_missing(monkeypatch, no_sleep):
    monkeypatch.setattr(server, "LIST_PAGE_SIZE", 2)
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS, page_size=2, send_last_page=False))
    out = run(A, due_date="2026-12-08")
    assert out["guard"]["tasks_checked"] == 4 and out["guard"]["still_moved"] == []


@pytest.mark.parametrize("kw", [{"start_date": "2026-12-21"}, {"due_date": "2026-11-30"}])
def test_start_after_existing_due_is_refused(monkeypatch, no_sleep, kw):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    out = run(A, **kw) if "due_date" in kw else run(X, **kw)
    assert "would be after" in out["error"] and not any(c[0] == "PUT" for c in fake.calls)


def test_diamond_is_fully_restored(monkeypatch, no_sleep):
    tasks = {**CHAIN, "86dddddd4": ("ABC-4", "2026-12-16", "2026-12-18")}
    deps = [(B, A), (C, A), ("86dddddd4", B), ("86dddddd4", C)]
    fake = install(monkeypatch, FakeClickUp(tasks, deps))
    out = run(A, due_date="2026-12-08")
    assert out["guard"]["still_moved"] == []
    assert fake.day("86dddddd4", "due_date") == "2026-12-18"


def test_cycle_back_to_the_target_is_skipped_not_restored(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS + [(A, C)]))
    out = run(A, due_date="2026-12-08")
    # B and C are upstream of A through the cycle: writing them back would move A again.
    assert sorted(out["guard"]["skipped"]) == ["ABC-2", "ABC-3"] and "warning" in out["guard"]
    assert [c[1] for c in fake.calls if c[0] == "PUT"] == [f"/task/{A}"]


def test_reread_failure_after_restore_is_unverified_not_still_moved(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    real_call, reads = fake.__call__, []

    def flaky(method, path, params=None, body=None, **kw):
        if path == "/list/L1/task" and params["page"] == "0":
            reads.append(1)
            if len(reads) == 3:  # before, after the write, then after the first restore
                return 0, {"error": "network", "detail": "ConnectionError: reset"}
        return real_call(method, path, params, body)

    monkeypatch.setattr(core, "_api", flaky)
    guard = run(A, due_date="2026-12-08")["guard"]
    assert "still_moved" not in guard and guard["error"]["error"] == "network"
    assert guard["warning"].startswith("could not re-read")


def test_target_read_back_failure_keeps_ok(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    real_call, gets = fake.__call__, []

    def flaky(method, path, params=None, body=None, **kw):
        if method == "GET" and path == f"/task/{X}":
            gets.append(1)
            if len(gets) == 2:
                return 0, {"error": "network", "detail": "ConnectionError: reset"}
        return real_call(method, path, params, body)

    monkeypatch.setattr(core, "_api", flaky)
    out = run(X, due_date="2026-12-22", restore_cascade=False)
    assert out["ok"] is True and "verified" not in out and out["read_back_error"]["error"] == "network"


def test_same_value_as_int_or_str_is_not_a_move():
    tasks = {"t": {"start": 1, "due": None}}
    assert server._moved(tasks, {"t": {"start": "1", "due": None}}, "x") == []
    assert server._moved(tasks, {"t": {"start": "2", "due": None}}, "x") == ["t"]


def test_target_read_back_retries_a_rate_limit(monkeypatch, no_sleep):
    fake = install(monkeypatch, FakeClickUp(CHAIN, DEPS))
    real_call, gets = fake.__call__, []

    def limited(method, path, params=None, body=None, **kw):
        if method == "GET" and path == f"/task/{X}":
            gets.append(1)
            if len(gets) == 2:
                return 429, {"err": "Rate limit reached", "ECODE": "APP_002"}
        return real_call(method, path, params, body)

    monkeypatch.setattr(core, "_api", limited)
    out = run(X, due_date="2026-12-22", restore_cascade=False)
    assert out["verified"] is True and len(gets) == 3
