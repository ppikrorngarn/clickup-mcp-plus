#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp>=1.22,<2",
#   "requests>=2.31",
# ]
# ///
"""clickup-mcp-plus: ClickUp operations the official ClickUp MCP server does not offer.

Talks to the ClickUp REST API v2 with a personal API token.

Configuration (environment variables):
  CLICKUP_API_TOKEN  Personal API token (pk_...). Required unless CLICKUP_ENV_FILE is set.
  CLICKUP_ENV_FILE   Optional path to a dotenv file that defines CLICKUP_API_TOKEN.
  CLICKUP_TEAM_ID    Optional workspace id, used for custom task ids (ABC-123) and
                     member lookup.
                     If unset, the server uses the token's workspace when it has exactly one.
  CLICKUP_TOOLSETS   Optional comma-separated tool groups to register (e.g. "points,members"),
                     or "all". If unset, all tools register.
  CLICKUP_UPLOAD_DIRS  Directories upload_attachment may read from, separated by the system path
                     separator (":" on macOS and Linux, ";" on Windows). If unset, uploads are
                     refused. A filesystem root ("/") is not accepted.

The token is never printed, logged, or returned in tool output.

Run: uv run --script server.py   (stdio transport)
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from datetime import date, datetime
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, StrictBool, StrictFloat, StrictInt, StrictStr

from mcp.server.fastmcp import FastMCP

from clickup_mcp_plus import core, points, checklists, members, fields
from clickup_mcp_plus.toolsets import toolset

# Re-exported for `import server` callers and tests; the live definitions are in the package.
from clickup_mcp_plus.core import (API, CUSTOM_ID_RE, SHORT_ID_RE, RATE_LIMIT_MAX_WAIT,
                                   _api, _api_retry, _err, _known_team_id, _rate_limit_wait,
                                   _read_task, _task_path, _team_id, _team_id_from, _token)
from clickup_mcp_plus.toolsets import DEFAULT_TOOLSETS, _TOOLSETS, _register_toolsets
from clickup_mcp_plus.fields import (get_custom_fields, clear_custom_field, set_custom_field)
from clickup_mcp_plus.members import (find_member, _ApiError, _workspace_members, MEMBER_CACHE_TTL)
from clickup_mcp_plus.checklists import (get_checklists, create_checklist, update_checklist_item, delete_checklist_item, delete_checklist)
from clickup_mcp_plus.points import (BULK_ITEM_INTERVAL, _points_error, _points_of,
                                     get_sprint_points, set_sprint_points, set_sprint_points_bulk)

mcp = FastMCP("clickup-mcp-plus")


# --- Lists -----------------------------------------------------------------

def _list_ref(entry) -> dict | None:
    if not isinstance(entry, dict) or entry.get("id") in (None, ""):
        return None
    return {"id": str(entry["id"]), "name": entry.get("name") or ""}


@toolset("lists")
def get_task_lists(task_id: str) -> str:
    """Show every list a task is on: its home list and any other lists it was added to.
    Read-only. A task added to a second list (for example a sprint list) keeps its home list;
    ClickUp returns the home list and the other lists separately, and this tool merges them so
    you can see every list in one call. task_id: custom id (ABC-123) or short id."""
    read_err, data = core._read_task(task_id)
    if read_err:
        return read_err
    home = _list_ref(data.get("list"))
    others, seen = [], {home["id"]} if home else set()
    for entry in data.get("locations") or []:
        ref = _list_ref(entry)
        if ref and ref["id"] not in seen:
            seen.add(ref["id"])
            others.append(ref)
    return json.dumps(
        {"task": data.get("custom_id") or data.get("id"), "home_list": home,
         "other_lists": others, "list_count": len(seen)},
        ensure_ascii=False,
    )

# --- Attachments -----------------------------------------------------------

UPLOAD_MAX_BYTES = 1024 ** 3  # read into memory; requests copies it into the body (~2x peak)
UPLOAD_TIMEOUT = (30, 900)  # connect, then up to 15 minutes between bytes


def _upload_roots() -> list[str]:
    raw = os.getenv("CLICKUP_UPLOAD_DIRS", "")
    return [os.path.realpath(os.path.expanduser(d.strip()))
            for d in raw.split(os.pathsep) if d.strip()]


def _inside(root: str, real: str) -> bool:
    try:
        return os.path.commonpath([root, real]) == root
    except ValueError:  # different drives on Windows
        return False


def _upload_source(path: str) -> tuple[str | None, os.stat_result | None, str | None]:
    """(real path, stat, None) if the file may be uploaded, else (None, None, reason)."""
    roots = [r for r in _upload_roots() if os.path.dirname(r) != r]  # drop filesystem roots
    if not roots:
        return None, None, ("uploads are off: set CLICKUP_UPLOAD_DIRS to the directories "
                            "upload_attachment may read from (not a filesystem root)")
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        return None, None, "path must be a non-empty string without NUL characters"
    try:
        real = os.path.realpath(os.path.expanduser(path.strip()))
    except (OSError, ValueError):
        return None, None, f"'{path}' cannot be resolved"
    root = next((r for r in roots if _inside(r, real)), None)
    if root is None:
        return None, None, f"'{path}' is outside CLICKUP_UPLOAD_DIRS"
    if any(part.startswith(".") for part in os.path.relpath(real, root).split(os.sep)):
        return None, None, f"'{path}' is a hidden file or inside a hidden directory"
    try:
        st = os.stat(real)
    except OSError:
        return None, None, f"'{path}' is not a file"
    if not stat.S_ISREG(st.st_mode):
        return None, None, f"'{path}' is not a regular file"
    if st.st_size == 0:
        return None, None, f"'{path}' is empty"
    if st.st_size > UPLOAD_MAX_BYTES:
        return None, None, f"'{path}' is larger than 1 GB"
    return real, st, None


def _read_checked(real: str, checked: os.stat_result) -> tuple[bytes | None, str | None]:
    """Read the file that was checked: refuse if it was swapped for a symlink or another file
    since, and never read past the size cap."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(real, flags)
    except OSError as exc:
        return None, f"cannot open the file: {exc.strerror}"
    with os.fdopen(fd, "rb") as fh:
        now = os.fstat(fh.fileno())
        if (now.st_dev, now.st_ino) != (checked.st_dev, checked.st_ino) or not stat.S_ISREG(now.st_mode):
            return None, "the file changed after it was checked; nothing was uploaded"
        content = fh.read(UPLOAD_MAX_BYTES + 1)
    if len(content) > UPLOAD_MAX_BYTES:
        return None, "the file grew past 1 GB after it was checked; nothing was uploaded"
    if not content:
        return None, "the file is empty"
    return content, None


def _safe_name(name: str) -> str:
    """A filename that encodes as UTF-8 (undecodable bytes become U+FFFD)."""
    return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


@toolset("attachments")
def upload_attachment(task_id: str, path: str, filename: str | None = None) -> str:
    """Upload a local file to a task as an attachment, then read the task back to verify it.
    For non-empty files up to 1 GB; no upload ticket. The file is held in memory while it is
    sent (about twice its size at peak). task_id: custom id (ABC-123) or short id. path: a
    regular file inside one of the CLICKUP_UPLOAD_DIRS directories (hidden files and
    directories are refused). filename: the name shown in ClickUp (default: the file's name).
    Large files can take minutes; the server answers nothing else meanwhile.
    This writes to ClickUp."""
    real, checked, reason = _upload_source(path)
    if reason:
        return json.dumps({"error": reason})
    name = _safe_name((filename or "").strip() or os.path.basename(real))
    if "/" in name or "\\" in name:
        return json.dumps({"error": "filename must not contain a path separator"})
    try:
        task_path, params = core._task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    content, problem = _read_checked(real, checked)
    if problem:
        return json.dumps({"error": problem})
    status, data = core._api("POST", f"{task_path}/attachment", params=params,
                        files={"attachment": (name, content)}, timeout=UPLOAD_TIMEOUT)
    if status != 200 or data.get("err"):
        return core._err(status, data)
    if not data.get("id"):
        return json.dumps({"error": "no_attachment_id", "status": status,
                           "detail": "ClickUp answered without an attachment id; the upload may "
                                     "have landed, check the task before retrying"})
    result = {"ok": True, "attachment_id": data["id"], "title": _safe_name(data.get("title") or name),
              "url": data.get("url"), "size_bytes": len(content)}
    read_err, read_data = core._read_task(task_id)
    if read_err:
        result.update({"write_status": status, "read_back_error": json.loads(read_err)})
        return json.dumps(result, ensure_ascii=False)
    ids = {str(a.get("id")) for a in read_data.get("attachments") or [] if isinstance(a, dict)}
    result.update({"task": read_data.get("custom_id") or read_data.get("id"),
                   "verified": str(data["id"]) in ids})
    return json.dumps(result, ensure_ascii=False)


# --- Dates -----------------------------------------------------------------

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


# --- Comments --------------------------------------------------------------

MENTION_RE = re.compile(r"<@(\d{1,15})>", re.ASCII)
COMMENT_MAX_CHARS = 10_000


def _comment_blocks(text: str, names: dict[int, str]) -> tuple[list[dict], list[int]]:
    """Split text on <@user_id> into ClickUp comment blocks: text runs and user tags.
    A tag needs the id as a string and the username: that is the shape mentions made in the
    ClickUp app have, with the user resolved and the name kept in place. An int id, or no
    username, stores a tag that reads back without the user or moves the name to the end."""
    blocks, mentions, pos = [], [], 0
    for match in MENTION_RE.finditer(text):
        if match.start() > pos:
            blocks.append({"text": text[pos:match.start()]})
        user_id = int(match.group(1))
        blocks.append({"type": "tag", "user": {"id": str(user_id), "username": names[user_id]}})
        mentions.append(user_id)
        pos = match.end()
    if pos < len(text):
        blocks.append({"text": text[pos:]})
    return blocks, mentions


def _resolved_tags(comment: dict) -> list[tuple[int, str]]:
    """(user id, username) of every tag block whose user ClickUp resolved."""
    tags = []
    for block in comment.get("comment") or []:
        if not isinstance(block, dict) or block.get("type") != "tag":
            continue
        user = block.get("user")
        if not isinstance(user, dict):
            continue
        try:
            tags.append((int(user.get("id")), str(user.get("username") or "")))
        except (TypeError, ValueError):
            pass
    return tags


def _member_names() -> dict[int, str]:
    return {int(m["id"]): m["username"] for m in members._workspace_members()
            if str(m["id"]).isdigit() and m["username"]}


@toolset("comments")
def create_task_comment(task_id: str, text: str,
                        notify_all: Annotated[bool, Field(strict=True)] = False) -> str:
    """Post a comment on a task with @mentions that notify the people mentioned, then read the
    comments back to verify each mention resolved to its user. Put <@user_id> where a mention
    goes, for example "Ready for QA, <@1234567> please check"; find_member gives the user ids,
    and each must be a workspace member, or nothing is posted. Plain text only (no markdown),
    and any other "<@...>" text is refused. notify_all: ClickUp's flag to also notify you, the
    comment's author. task_id: custom id (ABC-123) or short id.
    This posts to ClickUp as you and notifies the people it mentions."""
    if not isinstance(text, str) or not text.strip():
        return json.dumps({"error": "text must be a non-empty string"})
    if len(text) > COMMENT_MAX_CHARS:
        return json.dumps({"error": f"text is longer than {COMMENT_MAX_CHARS} characters"})
    if re.search(r"<@[^>]*>", MENTION_RE.sub("", text)):
        return json.dumps({"error": "a mention must be <@user_id> with a numeric user id of up to "
                                    "15 digits; other text in the form <@...> is not allowed"})
    try:
        path, params = core._task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    wanted = {int(m) for m in MENTION_RE.findall(text)}
    names: dict[int, str] = {}
    if wanted:
        try:
            names = _member_names()
            if wanted - set(names):  # maybe a new member: refresh the cached list once
                members._member_cache.clear()
                names = _member_names()
        except members._ApiError as exc:
            return core._err(exc.status, exc.data)
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        unknown = sorted(wanted - set(names))
        if unknown:
            return json.dumps({"error": "not a workspace member with a username; nothing was "
                                        "posted (find_member gives the ids)", "user_ids": unknown})
    blocks, mentions = _comment_blocks(text, names)
    body = {"comment": blocks, "notify_all": notify_all}
    status, data = core._api("POST", f"{path}/comment", params=params, body=body)
    if status != 200 or data.get("err"):
        return core._err(status, data)
    comment_id = str(data.get("id") or "")
    result = {"ok": True, "comment_id": comment_id or None, "mentions": mentions}
    if not comment_id:
        result.update({"verified": False, "detail": "ClickUp answered without a comment id"})
        return json.dumps(result, ensure_ascii=False)
    status, read = core._api_retry("GET", f"{path}/comment", params=params)
    if status != 200 or read.get("err"):
        result["read_back_error"] = json.loads(core._err(status, read))
        return json.dumps(result, ensure_ascii=False)
    posted = next((c for c in read.get("comments") or []
                   if isinstance(c, dict) and str(c.get("id")) == comment_id), None)
    if posted is None:
        result.update({"verified": False, "detail": "the comment was not in the read-back"})
        return json.dumps(result, ensure_ascii=False)
    tagged = _resolved_tags(posted)
    missing = []
    for user_id in dict.fromkeys(mentions):
        expected = (user_id, names[user_id])
        if tagged.count(expected) < mentions.count(user_id):
            missing.append(user_id)
    result.update({"text": posted.get("comment_text"), "verified": not missing})
    if missing:
        result["not_tagged"] = missing
    return json.dumps(result, ensure_ascii=False)


# Keep this the last statement before __main__: tools defined below it would not be registered.
_register_toolsets(mcp, os.getenv("CLICKUP_TOOLSETS"))


if __name__ == "__main__":
    mcp.run()
