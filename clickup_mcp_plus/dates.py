"""Task dates: set start and due dates, guarding against dependency cascades."""

from __future__ import annotations

import json
import re
import time
from datetime import date, datetime
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field

from clickup_mcp_plus import core
from clickup_mcp_plus.toolsets import toolset

DATE_HOUR = 4  # ClickUp stores a date without a time as 04:00 in the user's timezone
LIST_PAGE_SIZE = 100  # ClickUp returns up to 100 tasks a page
LIST_PAGE_LIMIT = 20
CASCADE_SETTLE_SECONDS = 2.0
_user_tz_cache: ZoneInfo | None = None


def _user_tz() -> ZoneInfo:
    """The token owner's ClickUp timezone (GET /user), cached; UTC if it cannot be read."""
    global _user_tz_cache
    if _user_tz_cache is None:
        status, data = core._api("GET", "/user")
        name = (data.get("user") or {}).get("timezone") if status == 200 else None
        try:
            _user_tz_cache = ZoneInfo(name) if name else ZoneInfo("UTC")
        except (ZoneInfoNotFoundError, ValueError):
            _user_tz_cache = ZoneInfo("UTC")
    return _user_tz_cache


def _parse_day(value) -> tuple[date | None, str | None]:
    """(date, None) for "YYYY-MM-DD", (None, None) for "" (clear), (None, error) otherwise."""
    if value == "":
        return None, None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        return None, f"dates must be 'YYYY-MM-DD' or '' to clear, got {value!r}"
    try:
        return date.fromisoformat(value.strip()), None
    except ValueError:
        return None, f"{value!r} is not a real date"


def _day_ms(day: date, tz: ZoneInfo) -> int:
    return int(datetime(day.year, day.month, day.day, DATE_HOUR, tzinfo=tz).timestamp() * 1000)


def _ms_day(value, tz: ZoneInfo) -> str | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _list_dates(list_id: str) -> tuple[str, dict[str, dict]]:
    """(error_json_or_empty, {task id: {custom_id, start, due, start_time, due_time, waits_on}})
    for every task on the list, closed tasks, subtasks and tasks added from other lists included."""
    tasks: dict[str, dict] = {}
    for page in range(LIST_PAGE_LIMIT):
        status, data = core._api_retry("GET", f"/list/{list_id}/task", params={
            "include_closed": "true", "subtasks": "true", "include_timl": "true", "page": str(page)})
        if status != 200 or data.get("err"):
            return core._err(status, data), {}
        for t in data.get("tasks") or []:
            tid = str(t.get("id"))
            tasks[tid] = {
                "custom_id": t.get("custom_id"), "start": t.get("start_date"), "due": t.get("due_date"),
                "start_time": bool(t.get("start_date_time")), "due_time": bool(t.get("due_date_time")),
                "waits_on": {str(d.get("depends_on")) for d in t.get("dependencies") or []
                             if isinstance(d, dict) and str(d.get("task_id")) == tid},
            }
        rows = data.get("tasks") or []
        if data.get("last_page") is True or len(rows) < LIST_PAGE_SIZE:
            return "", tasks
    return json.dumps({"error": "list_too_large",
                       "detail": f"more than {LIST_PAGE_LIMIT * LIST_PAGE_SIZE} tasks on list {list_id}"}), {}


def _moved(before: dict, after: dict, skip: str) -> list[str]:
    return [tid for tid, b in before.items()
            if tid != skip and tid in after
            and (str(b["start"]), str(b["due"])) != (str(after[tid]["start"]), str(after[tid]["due"]))]


def _most_upstream(moved: list[str], tasks: dict[str, dict]) -> str:
    """A moved task that waits on no other moved task, directly or through a chain."""
    moved_set = set(moved)
    return next((m for m in moved if not (_ancestors(m, tasks) - {m}) & moved_set), moved[0])


def _restore_body(b: dict, now: dict) -> dict:
    """Set back only the fields that moved, with their original time flags."""
    body = {}
    for field in ("start", "due"):
        if str(b[field]) != str(now[field]):
            body[f"{field}_date"] = int(b[field]) if b[field] else None
            body[f"{field}_date_time"] = b[f"{field}_time"]
    return body


def _ancestors(tid: str, tasks: dict[str, dict]) -> set[str]:
    seen, stack = set(), list(tasks.get(tid, {}).get("waits_on", ()))
    while stack:
        cur = stack.pop()
        if cur not in seen:
            seen.add(cur)
            stack.extend(tasks.get(cur, {}).get("waits_on", ()))
    return seen


@toolset("dates")
def set_task_dates(task_id: str, start_date: str | None = None, due_date: str | None = None,
                   restore_cascade: Annotated[bool, Field(strict=True)] = True) -> str:
    """Set a task's start and/or due date, guarding against "Reschedule dependencies".
    That ClickUp list setting shifts every task waiting on this one when its dates change. With
    restore_cascade (default), the tool snapshots the dates of every task on the task's home
    list (including tasks added to it from other lists), writes, reads the list again, and sets
    back the moved dates of any other task, most upstream first, then reports what moved, what
    was restored and anything still moved. Dependents that are only on other lists are not
    checked. Each restore re-reads the list, so a large cascade on a long list takes a while
    (about 60 requests and 30 seconds for 13 unrelated moves on 300 tasks).
    task_id: custom id (ABC-123) or short id. start_date, due_date: "YYYY-MM-DD" (a date
    without a time, in your ClickUp timezone), "" to clear, or omit to leave unchanged.
    This writes to ClickUp."""
    if start_date is None and due_date is None:
        return json.dumps({"error": "give start_date and/or due_date"})
    days = {}
    for field, value in (("start", start_date), ("due", due_date)):
        if value is not None:
            day, problem = _parse_day(value)
            if problem:
                return json.dumps({"error": problem})
            days[field] = day
    try:
        path, params = core._task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    read_err, task = core._read_task(task_id)
    if read_err:
        return read_err
    tz = _user_tz()
    internal_id = str(task.get("id"))
    name = task.get("custom_id") or internal_id
    final = {f: days[f].isoformat() if days[f] else None for f in days}
    for f in ("start", "due"):
        if f not in final:
            final[f] = _ms_day(task.get(f"{f}_date"), tz)
    if final["start"] and final["due"] and final["start"] > final["due"]:
        return json.dumps({"error": f"start_date {final['start']} would be after due_date "
                                    f"{final['due']}; nothing was changed", "task": name})

    list_id = str((task.get("list") or {}).get("id") or "")
    before: dict[str, dict] = {}
    if restore_cascade:
        if not list_id:
            return json.dumps({"error": "the task has no home list to guard; nothing was changed",
                               "task": name})
        snap_err, before = _list_dates(list_id)
        if snap_err:
            return json.dumps({"error": "guard_snapshot_failed", "task": name,
                               "detail": json.loads(snap_err), "note": "nothing was changed"})

    body = {}
    for field in days:
        body[f"{field}_date"] = _day_ms(days[field], tz) if days[field] else None
        body[f"{field}_date_time"] = False
    status, data = core._api_retry("PUT", path, params=params, body=body)
    if status != 200 or data.get("err"):
        return core._err(status, data)

    result = {"ok": True, "task": name, "timezone": str(tz)}
    status, after_task = core._api_retry("GET", path, params=params)
    if status != 200 or after_task.get("err"):
        result["read_back_error"] = json.loads(core._err(status, after_task))
    else:
        result["start_date"] = _ms_day(after_task.get("start_date"), tz)
        result["due_date"] = _ms_day(after_task.get("due_date"), tz)
        result["verified"] = all(
            result[f"{f}_date"] == (days[f].isoformat() if days[f] else None) for f in days)
    if not restore_cascade:
        return json.dumps(result, ensure_ascii=False)

    time.sleep(CASCADE_SETTLE_SECONDS)
    snap_err, now = _list_dates(list_id)
    if snap_err:
        result["guard"] = {"list_id": list_id, "error": json.loads(snap_err),
                           "detail": "could not re-read the list; check its dates by hand"}
        return json.dumps(result, ensure_ascii=False)

    def describe(tid: str, current: dict) -> dict:
        b, a = before[tid], current[tid]
        return {"task": b["custom_id"] or tid,
                "start": [_ms_day(b["start"], tz), _ms_day(a["start"], tz)],
                "due": [_ms_day(b["due"], tz), _ms_day(a["due"], tz)]}

    moved = _moved(before, now, internal_id)
    cascade = [describe(tid, now) for tid in moved]
    # A moved task the target itself waits on (only possible with a dependency cycle): setting
    # it back would move the target again, so it is left for a person to decide.
    upstream = _ancestors(internal_id, before)
    skipped = [m for m in moved if m in upstream]
    restored, failed, verified_now = [], [], True
    for _ in range(len(moved) * 2):
        todo = [m for m in _moved(before, now, internal_id) if m not in failed and m not in skipped]
        if not todo:
            break
        tid = _most_upstream(todo, before)
        status, data = core._api_retry("PUT", f"/task/{tid}", body=_restore_body(before[tid], now[tid]))
        if status != 200 or data.get("err"):
            failed.append(tid)
        elif (before[tid]["custom_id"] or tid) not in restored:
            restored.append(before[tid]["custom_id"] or tid)
        time.sleep(CASCADE_SETTLE_SECONDS)
        snap_err, fresh = _list_dates(list_id)
        if snap_err:
            verified_now = False
            break
        now = fresh
    guard = {"list_id": list_id, "tasks_checked": len(before), "moved_by_cascade": cascade,
             "restored": restored}
    if verified_now:
        still = _moved(before, now, internal_id)
        guard["still_moved"] = [describe(t, now) for t in still if t in now]
        if skipped:
            guard["skipped"] = [before[t]["custom_id"] or t for t in skipped]
        if still:
            guard["warning"] = "some dates are still moved; set them back by hand"
    else:
        guard["error"] = json.loads(snap_err)
        guard["warning"] = "could not re-read the list after restoring; check its dates by hand"
    result["guard"] = guard
    return json.dumps(result, ensure_ascii=False)
