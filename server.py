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
import math
from decimal import Decimal, InvalidOperation
import os
import re
import stat
import sys
import time
import unicodedata
import urllib.parse
from datetime import date, datetime, timezone
from typing import Annotated, Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from pydantic import Field, StrictBool, StrictFloat, StrictInt, StrictStr

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("clickup-mcp-plus")

API = "https://api.clickup.com/api/v2"
CUSTOM_ID_RE = re.compile(r"^[A-Za-z]{2,10}-\d+$")
SHORT_ID_RE = re.compile(r"^[a-z0-9]{7,12}$", re.IGNORECASE)

_team_id_cache: str | None = None
_last_headers: dict[str, str] = {}

# Toolsets: each tool belongs to one group; CLICKUP_TOOLSETS picks the groups to register.
DEFAULT_TOOLSETS = ("all",)  # used when CLICKUP_TOOLSETS is unset or empty
_TOOLSETS: dict[str, list[Callable]] = {}


def toolset(group: str) -> Callable[[Callable], Callable]:
    """Mark a function as a tool in `group`. Registration happens in _register_toolsets()."""
    def wrap(fn: Callable) -> Callable:
        _TOOLSETS.setdefault(group, []).append(fn)
        return fn
    return wrap


def _enabled_groups(raw: str | None) -> list[str]:
    """Parse CLICKUP_TOOLSETS. Unknown names are ignored with a warning on stderr."""
    names = [n.strip().lower() for n in (raw or "").split(",") if n.strip()] or list(DEFAULT_TOOLSETS)
    unknown = [n for n in names if n != "all" and n not in _TOOLSETS]
    if unknown:
        print(f"clickup-mcp-plus: ignoring unknown toolset(s): {', '.join(unknown)} "
              f"(known: {', '.join(sorted(_TOOLSETS))}, all)", file=sys.stderr)
    if "all" in names:
        return list(_TOOLSETS)
    return [n for n in dict.fromkeys(names) if n in _TOOLSETS]


def _register_toolsets(server: FastMCP, raw: str | None) -> list[str]:
    """Add the tools of the enabled groups to `server`; returns the registered tool names."""
    registered = []
    for group in _enabled_groups(raw):
        for fn in _TOOLSETS[group]:
            server.add_tool(fn)
            registered.append(fn.__name__)
    return registered


def _token() -> str | None:
    tok = os.getenv("CLICKUP_API_TOKEN")
    if tok:
        return tok.strip()
    env_file = os.getenv("CLICKUP_ENV_FILE")
    if not env_file:
        return None
    try:
        with open(os.path.expanduser(env_file), encoding="utf-8-sig") as fh:
            for line in fh:
                match = re.match(r"""^\s*(?:export\s+)?CLICKUP_API_TOKEN\s*=\s*"""
                                 r"""(?:"([^"]*)"|'([^']*)'|([^\s#"'][^\s#]*))\s*(?:#.*)?$""", line)
                value = next((g for g in match.groups() if g), None) if match else None
                if value:
                    return value
    except OSError:
        pass
    return None


def _api(method: str, path: str, params: dict[str, str] | None = None,
         body: dict | None = None, files: dict | None = None,
         timeout: float | tuple[float, float] = 30) -> tuple[int, dict]:
    token = _token()
    if not token:
        return 0, {"error": "no_token",
                   "detail": "Set CLICKUP_API_TOKEN, or CLICKUP_ENV_FILE pointing to a file that defines it"}
    if not token.isascii() or any(ch.isspace() or not ch.isprintable() for ch in token):
        return 0, {"error": "invalid_token",
                   "detail": "CLICKUP_API_TOKEN must be printable ASCII with no spaces"}
    headers = {"Authorization": token}
    extra = {}
    if files is None:
        headers["Content-Type"] = "application/json"
    else:
        extra["files"] = files  # requests sets the multipart Content-Type itself
    try:
        resp = requests.request(method, f"{API}{path}", headers=headers,
                                params=params, json=body, timeout=timeout, **extra)
    except requests.RequestException as exc:
        # Some requests errors quote header values; never let the token reach tool output.
        detail = f"{type(exc).__name__}: {exc}"
        for form in {token, repr(token)[1:-1]}:
            detail = detail.replace(form, "[token]")
        return 0, {"error": "network", "detail": detail}
    _last_headers.clear()
    _last_headers.update({str(k).lower(): v for k, v in dict(resp.headers or {}).items()})
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, {"error": "invalid_json", "body": resp.text[:200]}


def _team_id() -> str:
    """Workspace id for custom task ids: CLICKUP_TEAM_ID, else the token's only workspace."""
    known = _known_team_id()
    if known:
        return known
    status, data = _api("GET", "/team")
    if status != 200:
        raise ValueError(data.get("detail") or data.get("err") or f"workspace lookup failed ({status})")
    return _team_id_from(data)


def _known_team_id() -> str | None:
    """The workspace id from the cache or CLICKUP_TEAM_ID, without calling the API."""
    global _team_id_cache
    if _team_id_cache:
        return _team_id_cache
    env_id = os.getenv("CLICKUP_TEAM_ID", "").strip()
    if env_id:
        _team_id_cache = env_id
    return _team_id_cache


def _team_id_from(data: dict) -> str:
    """Pick the workspace from a GET /team payload: only when the token sees exactly one."""
    global _team_id_cache
    teams = data.get("teams", [])
    if len(teams) != 1:
        raise ValueError(
            "A workspace id is needed: set CLICKUP_TEAM_ID "
            f"(token sees {len(teams)} workspaces)"
        )
    _team_id_cache = str(teams[0]["id"])
    return _team_id_cache


def _task_path(task_id: str) -> tuple[str, dict[str, str]]:
    """Custom ids (ABC-123) need custom_task_ids + team_id query params; short ids don't."""
    tid = task_id.strip()
    if CUSTOM_ID_RE.match(tid):
        return (f"/task/{urllib.parse.quote(tid.upper())}",
                {"custom_task_ids": "true", "team_id": _team_id()})
    if SHORT_ID_RE.match(tid):
        return f"/task/{tid}", {}
    raise ValueError(
        f"Unrecognised task id '{task_id}': use a custom id (ABC-123) or a short id (86abc1xyz)"
    )


def _points_of(data: dict) -> float | None:
    """v2 returns points either as a number or as {'current': n} depending on endpoint."""
    points = data.get("points")
    if isinstance(points, dict):
        return points.get("current")
    if isinstance(points, (int, float)):
        return float(points)
    return None


def _points_error(points) -> str | None:
    """Sprint Points must be a finite number from 0.5 to 40 in whole or half steps."""
    if (isinstance(points, bool) or not isinstance(points, (int, float))
            or not math.isfinite(points) or points <= 0 or points > 40):
        return "points must be a number from 0.5 to 40"
    if points * 2 != int(points * 2):
        return "points must be a whole or half number (0.5 steps)"
    return None


def _err(status: int, data: dict) -> str:
    detail = data.get("detail") or data.get("err")
    return json.dumps({"error": data.get("error") or data.get("ECODE") or "unknown", "status": status,
                       **({"detail": detail} if detail else {})}, ensure_ascii=False)


def _read_task(task_id: str) -> tuple[str, dict]:
    """GET the task; returns (error_json_or_empty, data)."""
    try:
        path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)}), {}
    status, data = _api("GET", path, params=params)
    if status != 200 or data.get("err"):
        return _err(status, data), {}
    return "", data


@toolset("points")
def set_sprint_points(task_id: str, points: Annotated[float, Field(strict=True)]) -> str:
    """Set Sprint Points (ClickUp's native points estimate) on a task, then read it back to verify.
    task_id: custom id (ABC-123) or short id. points: 0.5 to 40, in whole or half steps.
    On a rate limit (429) it waits for the reset (at most 30 seconds) and retries once.
    This writes to ClickUp."""
    points_error = _points_error(points)
    if points_error:
        return json.dumps({"error": points_error})
    try:
        path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    status, data = _api_retry("PUT", path, params=params, body={"points": points})
    if status != 200 or data.get("err"):
        return _err(status, data)
    read_err, read_data = _read_task(task_id)
    if read_err:
        return json.dumps({"ok": True, "write_status": status, "read_back_error": json.loads(read_err)})
    current = _points_of(read_data)
    return json.dumps(
        {"ok": True, "task": read_data.get("custom_id") or read_data.get("id"),
         "points": current, "requested": points,
         "status": (read_data.get("status") or {}).get("status", ""),
         "verified": current == float(points)},
        ensure_ascii=False,
    )


@toolset("points")
def get_sprint_points(task_id: str) -> str:
    """Read Sprint Points and status for a task without writing. Custom id or short id."""
    read_err, read_data = _read_task(task_id)
    if read_err:
        return read_err
    return json.dumps(
        {"task": read_data.get("custom_id") or read_data.get("id"),
         "points": _points_of(read_data),
         "status": (read_data.get("status") or {}).get("status", "")},
        ensure_ascii=False,
    )


# --- Bulk Sprint Points -----------------------------------------------------

BULK_MAX_ITEMS = 20        # about 26 s per call: stays inside typical MCP client tool timeouts
BULK_ITEM_INTERVAL = 1.3   # seconds per item (one PUT + one GET): about 92 req/min, under 100
RATE_LIMIT_MAX_WAIT = 30.0


def _rate_limit_wait() -> float:
    """Seconds until X-RateLimit-Reset (a unix timestamp) from the last response."""
    reset = _last_headers.get("x-ratelimit-reset")
    try:
        wait = float(reset) - time.time()
    except (TypeError, ValueError):
        wait = RATE_LIMIT_MAX_WAIT
    return min(max(wait, 1.0), RATE_LIMIT_MAX_WAIT)


def _dedup_key(tid: str) -> str:
    """Custom ids are case-insensitive (abc-1 is ABC-1); short ids are sent exactly as given."""
    return tid.upper() if CUSTOM_ID_RE.match(tid) else tid


def _api_retry(method: str, path: str, params: dict[str, str] | None = None,
               body: dict | None = None) -> tuple[int, dict]:
    """_api, but on HTTP 429 wait for the rate-limit reset and retry once."""
    status, data = _api(method, path, params=params, body=body)
    if status == 429:
        time.sleep(_rate_limit_wait())
        status, data = _api(method, path, params=params, body=body)
    return status, data


@toolset("points")
def set_sprint_points_bulk(items: list[dict[str, Any]]) -> str:
    """Set Sprint Points on several tasks in one call, for estimation passes.
    items: up to 20 of {"task_id": "ABC-123", "points": 3}. Same rules as set_sprint_points.
    Every item is validated first; if any is invalid, nothing is written.
    Writes run one at a time, paced for ClickUp's rate limit, and each task is read back.
    This writes to ClickUp."""
    if not isinstance(items, list) or not items:
        return json.dumps({"error": "items must be a non-empty list of {task_id, points}"})
    if len(items) > BULK_MAX_ITEMS:
        return json.dumps({"error": f"at most {BULK_MAX_ITEMS} items per call (got {len(items)})"})

    errors, seen = [], set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append({"index": index, "error": "item must be an object with task_id and points"})
            continue
        task_id = item.get("task_id")
        tid = task_id.strip() if isinstance(task_id, str) else ""
        problems = []
        if not (CUSTOM_ID_RE.match(tid) or SHORT_ID_RE.match(tid)):
            problems.append("task_id must be a custom id (ABC-123) or a short id (86abc1xyz)")
        elif _dedup_key(tid) in seen:
            problems.append("duplicate task_id")
        else:
            seen.add(_dedup_key(tid))
        points_error = _points_error(item.get("points"))
        if points_error:
            problems.append(points_error)
        if problems:
            errors.append({"index": index, "task_id": task_id, "error": "; ".join(problems)})
    if errors:
        return json.dumps({"error": "validation_failed", "written": 0, "errors": errors},
                          ensure_ascii=False)

    results: list[dict] = []
    stop_reason = None  # once set, the remaining items are reported as not attempted
    lookup_failed = False  # once set, the remaining custom-id items are skipped
    last_start = None
    for item in items:
        task_id, points = item["task_id"].strip(), item["points"]
        result: dict[str, Any] = {"task": task_id, "requested": points, "points": None,
                                  "verified": False}
        results.append(result)
        skip = stop_reason or (lookup_failed and CUSTOM_ID_RE.match(task_id))
        if skip:
            result["error"] = {"error": "not_attempted", "stage": "skipped",
                               "detail": stop_reason or "workspace lookup failed"}
            continue
        if last_start is not None:
            pause = BULK_ITEM_INTERVAL - (time.monotonic() - last_start)
            if pause > 0:
                time.sleep(pause)
        last_start = time.monotonic()
        try:
            path, params = _task_path(task_id)
        except ValueError as exc:
            # Only a failed workspace lookup gets here (ids were validated). It would fail the
            # same way for every remaining custom id, but short ids need no workspace.
            result["error"] = {"error": "workspace_lookup", "detail": str(exc), "stage": "lookup"}
            lookup_failed = True
            continue
        for stage, method, body in (("write", "PUT", {"points": points}), ("read_back", "GET", None)):
            status, data = _api_retry(method, path, params=params, body=body)
            if status != 200 or data.get("err"):
                if status == 429:
                    stop_reason = "rate limit still reached"
                result["error"] = {**json.loads(_err(status, data)), "stage": stage}
                break
        if "error" in result:
            continue
        current = _points_of(data)
        result.update(task=data.get("custom_id") or data.get("id") or task_id,
                      points=current, verified=current == float(points))

    verified_count = sum(1 for r in results if r["verified"])
    failed_count = len(results) - verified_count
    return json.dumps(
        {"summary": {"ok": failed_count == 0, "verified_count": verified_count,
                     "failed_count": failed_count},
         "results": results},
        ensure_ascii=False,
    )


# --- Checklists -------------------------------------------------------------

CHECKLIST_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _order(value) -> float:
    """Sort key for orderindex: ClickUp sends numbers or numeric strings; anything else sorts last."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return math.inf


def _checklist_ref(value: str, what: str) -> str:
    """Checklist and item ids are UUIDs; reject anything that could change the URL path."""
    ref = (value or "").strip().lower()
    if not CHECKLIST_ID_RE.match(ref):
        raise ValueError(f"Unrecognised {what} '{value}'")
    return ref


def _checklists_of(task: dict) -> list[dict]:
    """Compact view of task.checklists[] with items[] and their resolved state."""
    out = []
    for cl in task.get("checklists") or []:
        items = sorted(cl.get("items") or [], key=lambda i: _order(i.get("orderindex")))
        out.append({
            "id": cl.get("id"),
            "name": cl.get("name"),
            "resolved": cl.get("resolved"),
            "unresolved": cl.get("unresolved"),
            "items": [{"id": i.get("id"), "name": i.get("name"),
                       "resolved": bool(i.get("resolved")),
                       **({"parent": i["parent"]} if i.get("parent") else {})}
                      for i in items],
        })
    return out


def _find_checklist(checklists: list[dict], checklist_id: str) -> dict | None:
    return next((c for c in checklists if str(c["id"]).lower() == checklist_id), None)


@toolset("checklists")
def get_checklists(task_id: str) -> str:
    """List a task's checklists with their items and resolved state. Read-only.
    task_id: custom id (ABC-123) or short id."""
    read_err, read_data = _read_task(task_id)
    if read_err:
        return read_err
    return json.dumps(
        {"task": read_data.get("custom_id") or read_data.get("id"),
         "checklists": _checklists_of(read_data)},
        ensure_ascii=False,
    )


@toolset("checklists")
def create_checklist(task_id: str, name: str, items: list[str] | None = None) -> str:
    """Create a checklist on a task and add items to it, then read the task back to verify.
    task_id: custom id (ABC-123) or short id. items: item names, added in order.
    Returns checklist_id and the item ids. This writes to ClickUp."""
    name = (name or "").strip()
    items = [str(i).strip() for i in (items or [])]
    if not name:
        return json.dumps({"error": "name must not be empty"})
    if any(not i for i in items):
        return json.dumps({"error": "item names must not be empty"})
    try:
        path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    status, data = _api("POST", f"{path}/checklist", params=params, body={"name": name})
    checklist_id = str((data.get("checklist") or {}).get("id") or "").lower() or None
    if status != 200 or data.get("err") or not checklist_id:
        return _err(status, data)

    item_ids: list[str] = []
    for item in items:
        before = {str(i.get("id")).lower() for i in (data.get("checklist") or {}).get("items") or []}
        status, data = _api("POST", f"/checklist/{checklist_id}/checklist_item", body={"name": item})
        if status != 200 or data.get("err"):
            return json.dumps({"ok": False, "checklist_id": checklist_id, "item_ids": item_ids,
                               "failed_item": item, **json.loads(_err(status, data))},
                              ensure_ascii=False)
        added = [i for i in (data.get("checklist") or {}).get("items") or []
                 if str(i.get("id")).lower() not in before and i.get("name") == item]
        item_ids.append(str(added[-1]["id"]).lower() if added else None)

    read_err, read_data = _read_task(task_id)
    if read_err:
        return json.dumps({"ok": True, "checklist_id": checklist_id, "item_ids": item_ids,
                           "write_status": status, "read_back_error": json.loads(read_err)},
                          ensure_ascii=False)
    found = _find_checklist(_checklists_of(read_data), checklist_id)
    found_items = {str(i["id"]).lower(): i["name"] for i in (found or {}).get("items", [])}
    verified = (found is not None and found["name"] == name
                and None not in item_ids
                and all(found_items.get(iid) == nm for iid, nm in zip(item_ids, items)))
    return json.dumps(
        {"ok": True, "task": read_data.get("custom_id") or read_data.get("id"),
         "checklist_id": checklist_id, "item_ids": item_ids,
         "checklist": found, "verified": verified},
        ensure_ascii=False,
    )


def _not_on_task(task_id: str, checklist_id: str, item_id: str | None = None,
                 action: str = "deleted") -> str:
    """Before an update or delete: confirm the checklist (and item) are on task_id. Returns an
    error JSON string, or "" when they are. Stops a wrong task_id from changing data and then
    reading back as if nothing happened (or, for deletes, as "deleted")."""
    read_err, read_data = _read_task(task_id)
    if read_err:
        return read_err
    checklist = _find_checklist(_checklists_of(read_data), checklist_id)
    if checklist is None:
        return json.dumps({"error": f"checklist {checklist_id} is not on task {task_id}; nothing {action}"})
    if item_id and item_id not in [str(i["id"]).lower() for i in checklist.get("items", [])]:
        return json.dumps({"error": f"item {item_id} is not in checklist {checklist_id}; nothing {action}"})
    return ""


@toolset("checklists")
def update_checklist_item(checklist_id: str, item_id: str,
                          resolved: Annotated[bool | None, Field(strict=True)] = None,
                          name: str | None = None, task_id: str | None = None) -> str:
    """Resolve, unresolve or rename a checklist item, then verify the change.
    Pass task_id (custom or short id) to check the item is on that task first and to verify by
    reading the task back; otherwise the checklist ClickUp returns from the update is used.
    This writes to ClickUp."""
    try:
        cid = _checklist_ref(checklist_id, "checklist_id")
        iid = _checklist_ref(item_id, "item_id")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    body: dict = {}
    if resolved is not None:
        body["resolved"] = bool(resolved)
    if name is not None:
        if not name.strip():
            return json.dumps({"error": "name must not be empty"})
        body["name"] = name.strip()
    if not body:
        return json.dumps({"error": "nothing to update: pass resolved and/or name"})
    if task_id:
        mismatch = _not_on_task(task_id, cid, iid, action="updated")
        if mismatch:
            return mismatch
    status, data = _api("PUT", f"/checklist/{cid}/checklist_item/{iid}", body=body)
    if status != 200 or data.get("err"):
        return _err(status, data)

    checklist = (_checklists_of({"checklists": [data.get("checklist") or {}]}) or [None])[0]
    source = "update_response"
    if task_id:
        read_err, read_data = _read_task(task_id)
        if read_err:
            return json.dumps({"ok": True, "write_status": status,
                               "read_back_error": json.loads(read_err)})
        checklist = _find_checklist(_checklists_of(read_data), cid)
        source = "task_read_back"
    item = next((i for i in (checklist or {}).get("items", []) if str(i["id"]).lower() == iid), None)
    verified = item is not None and all(item.get(k) == v for k, v in body.items())
    return json.dumps(
        {"ok": True, "checklist_id": cid, "item": item, "requested": body,
         "verified_from": source, "verified": verified},
        ensure_ascii=False,
    )


@toolset("checklists")
def delete_checklist_item(checklist_id: str, item_id: str, task_id: str | None = None) -> str:
    """Delete one checklist item. Pass task_id (custom or short id) to check the item is on that
    task first and to verify it is gone afterwards; without it, verified is null.
    This deletes data in ClickUp."""
    try:
        cid = _checklist_ref(checklist_id, "checklist_id")
        iid = _checklist_ref(item_id, "item_id")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    if task_id:
        mismatch = _not_on_task(task_id, cid, iid)
        if mismatch:
            return mismatch
    status, data = _api("DELETE", f"/checklist/{cid}/checklist_item/{iid}")
    if status != 200 or data.get("err"):
        return _err(status, data)
    if not task_id:
        return json.dumps({"ok": True, "checklist_id": cid, "item_id": iid, "verified": None})
    read_err, read_data = _read_task(task_id)
    if read_err:
        return json.dumps({"ok": True, "write_status": status,
                           "read_back_error": json.loads(read_err)})
    checklist = _find_checklist(_checklists_of(read_data), cid)
    remaining = [str(i["id"]).lower() for i in (checklist or {}).get("items", [])]
    return json.dumps({"ok": True, "checklist_id": cid, "item_id": iid,
                       "verified": iid not in remaining})


@toolset("checklists")
def delete_checklist(checklist_id: str, task_id: str | None = None) -> str:
    """Delete a whole checklist and its items. Pass task_id (custom or short id) to check the
    checklist is on that task first and to verify it is gone afterwards; without it, verified is
    null. This deletes data in ClickUp."""
    try:
        cid = _checklist_ref(checklist_id, "checklist_id")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    if task_id:
        mismatch = _not_on_task(task_id, cid)
        if mismatch:
            return mismatch
    status, data = _api("DELETE", f"/checklist/{cid}")
    if status != 200 or data.get("err"):
        return _err(status, data)
    if not task_id:
        return json.dumps({"ok": True, "checklist_id": cid, "verified": None})
    read_err, read_data = _read_task(task_id)
    if read_err:
        return json.dumps({"ok": True, "write_status": status,
                           "read_back_error": json.loads(read_err)})
    gone = _find_checklist(_checklists_of(read_data), cid) is None
    return json.dumps({"ok": True, "checklist_id": cid, "verified": gone})


# --- Members ----------------------------------------------------------------

MEMBER_CACHE_TTL = 300  # seconds
_member_cache: dict[str, tuple[float, list[dict]]] = {}

# Match tiers, best first. Lower rank wins.
_MATCH_RANK = {"exact": 0, "prefix": 1, "token_prefix": 2, "initials": 3, "substring": 4}


def _fold(text: str) -> str:
    """Case- and accent-insensitive form for matching."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold().strip()


def _tokens(text: str) -> list[str]:
    return [tok for tok in re.split(r"[\s._\-@,()]+", _fold(text)) if tok]


class _ApiError(Exception):
    """An API call failed; find_member reports it in the shared _err shape."""

    def __init__(self, status: int, data: dict):
        super().__init__(status)
        self.status, self.data = status, data


def _workspace_members() -> list[dict]:
    """Members of the configured workspace, cached in-process for MEMBER_CACHE_TTL seconds.
    One GET /team serves both the member list and, when needed, the workspace id."""
    team_id = _known_team_id()
    cached = _member_cache.get(team_id) if team_id else None
    if cached and time.monotonic() - cached[0] < MEMBER_CACHE_TTL:
        return cached[1]
    status, data = _api("GET", "/team")
    if status != 200 or data.get("err"):
        raise _ApiError(status, data)
    team_id = team_id or _team_id_from(data)
    team = next((t for t in data.get("teams", []) if str(t.get("id")) == team_id), None)
    if team is None:
        raise ValueError(f"Workspace {team_id} is not visible to this token")
    members = []
    for entry in team.get("members", []):
        user = entry.get("user") or {}
        if user.get("id") is None:
            continue
        members.append({"id": user.get("id"), "username": user.get("username") or "",
                        "email": user.get("email") or "", "initials": user.get("initials") or ""})
    _member_cache[team_id] = (time.monotonic(), members)
    return members


def _match_member(query: str, member: dict) -> tuple[str, str] | None:
    """Best (tier, reason) for one member, or None. query is already folded."""
    username = _fold(member["username"])
    local = _fold(member["email"].split("@", 1)[0])
    name_tokens = _tokens(member["username"])
    email_tokens = _tokens(local)
    initials = {_fold(member["initials"])} if member["initials"] else set()
    if len(name_tokens) > 1:
        initials.add("".join(tok[0] for tok in name_tokens))
    initials.discard("")

    if query == username:
        return "exact", "username"
    if "@" in query:
        return ("exact", "email") if member["email"] and query == _fold(member["email"]) else None
    if query in name_tokens:
        return "exact", "name token"
    if local and query == local:
        return "exact", "email local part"
    if query in email_tokens:
        return "exact", "email token"
    if username.startswith(query):
        return "prefix", "username"
    if local.startswith(query):
        return "prefix", "email local part"
    if any(tok.startswith(query) for tok in name_tokens):
        return "token_prefix", "name token"
    if any(tok.startswith(query) for tok in email_tokens):
        return "token_prefix", "email token"
    if query in initials:
        return "initials", "initials"
    if query in username:
        return "substring", "username"
    if query in local:
        return "substring", "email local part"
    return None


@toolset("members")
def find_member(query: str, limit: Annotated[int, Field(strict=True)] = 5) -> str:
    """Find workspace members by name, nickname, email or initials. Read-only.
    Matches the username, each name token, the email local part and initials, case- and
    accent-insensitively, so a short name or nickname finds a member whose username is the full
    name. A query with "@" must be the whole username or email address.
    Ranking: exact > prefix > token prefix > initials > substring.
    limit: 1 to 50 results (default 5). The member list is cached for 5 minutes."""
    q = _fold(query if isinstance(query, str) else "")
    if not q:
        return json.dumps({"error": "query must be a non-empty string"})
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 50:
        return json.dumps({"error": "limit must be an integer from 1 to 50"})
    try:
        members = _workspace_members()
    except _ApiError as exc:
        return _err(exc.status, exc.data)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    scored = []
    for member in members:
        hit = _match_member(q, member)
        if hit:
            tier, field = hit
            scored.append((_MATCH_RANK[tier], _fold(member["username"]), member, f"{tier}: {field}"))
    scored.sort(key=lambda row: (row[0], row[1]))
    matches = [{**member, "match": reason} for _, _, member, reason in scored[:limit]]
    return json.dumps({"query": query.strip(), "total_matches": len(scored), "matches": matches},
                      ensure_ascii=False)


# --- Custom fields ----------------------------------------------------------

FIELD_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _options(field: dict) -> list[dict]:
    return (field.get("type_config") or {}).get("options") or []


def _option_name(opt: dict) -> str:
    """drop_down options carry `name`; labels options carry `label`."""
    return str(opt.get("name") if opt.get("name") is not None else opt.get("label") or "")


def _selected_option(field: dict, value) -> dict | None:
    """drop_down values come back as the option orderindex (sometimes the option id)."""
    if isinstance(value, str) and value.isdigit():
        value = int(value)  # an orderindex may come back as a digit string
    for opt in _options(field):
        if value == opt.get("id") or (isinstance(value, int) and not isinstance(value, bool)
                                      and value == opt.get("orderindex")):
            return {"id": opt.get("id"), "name": opt.get("name")}
    return None


def _has_value(value) -> bool:
    return value not in (None, "", [], {})


def _find_field(task: dict, field_id: str) -> dict | None:
    return next((f for f in task.get("custom_fields") or []
                 if str(f.get("id", "")).lower() == field_id), None)


@toolset("fields")
def get_custom_fields(task_id: str) -> str:
    """List a task's custom fields without writing: id, name, type and current value.
    drop_down and labels fields also list their options ({id, name}), and drop_down fields the
    selected option. Use it to find the field_id and option names for set_custom_field and
    clear_custom_field.
    task_id: custom id (ABC-123) or short id."""
    read_err, read_data = _read_task(task_id)
    if read_err:
        return read_err
    fields = []
    for field in read_data.get("custom_fields") or []:
        value = field.get("value")
        item = {"id": field.get("id"), "name": field.get("name"), "type": field.get("type"),
                "value": value, "has_value": _has_value(value)}
        if field.get("type") in ("drop_down", "labels"):
            item["options"] = [{"id": opt.get("id"), "name": _option_name(opt)}
                               for opt in _options(field)]
        if field.get("type") == "drop_down":
            item["selected"] = _selected_option(field, value) if _has_value(value) else None
        fields.append(item)
    return json.dumps(
        {"task": read_data.get("custom_id") or read_data.get("id"), "custom_fields": fields},
        ensure_ascii=False,
    )


@toolset("fields")
def clear_custom_field(task_id: str, field_id: str) -> str:
    """Remove a custom field's value from a task (works for dropdowns, which cannot be set
    to an empty value), then read the task back to verify the field is empty.
    The task is read first: a field that is not on the task is refused and nothing is cleared,
    and the result keeps the previous value (and, for dropdowns, the previous option id and name)
    so it can be set again. task_id: custom id (ABC-123) or short id. field_id: the field's
    uuid (see get_custom_fields). This deletes the field's value in ClickUp."""
    fid = (field_id or "").strip().lower()
    if not FIELD_ID_RE.match(fid):
        return json.dumps({"error": f"field_id must be a custom field uuid, got '{field_id}'"})
    try:
        path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    read_err, before = _read_task(task_id)
    if read_err:
        return read_err
    field = _find_field(before, fid)
    task = before.get("custom_id") or before.get("id")
    if field is None:
        return json.dumps({"error": "field_not_on_task", "task": task, "field_id": fid,
                           "detail": "the field is not on this task; nothing was cleared"})
    previous = field.get("value")
    result = {"ok": True, "task": task, "field_id": fid, "field": field.get("name"),
              "type": field.get("type"), "previous_value": previous}
    if field.get("type") == "drop_down":
        result["previous_option"] = _selected_option(field, previous) if _has_value(previous) else None
    if not _has_value(previous):
        result.update({"value": previous, "verified": True, "detail": "already empty; nothing sent"})
        return json.dumps(result, ensure_ascii=False)

    status, data = _api("DELETE", f"{path}/field/{fid}", params=params)
    if status != 200 or data.get("err"):
        return json.dumps({**json.loads(_err(status, data)), "task": task, "field_id": fid},
                          ensure_ascii=False)
    read_err, after = _read_task(task_id)
    if read_err:
        result.update({"write_status": status, "read_back_error": json.loads(read_err)})
        return json.dumps(result, ensure_ascii=False)
    field = _find_field(after, fid)
    if field is None:
        result.update({"verified": False, "detail": "field not found on the task after the write"})
    else:
        result.update({"value": field.get("value"), "verified": not _has_value(field.get("value"))})
    return json.dumps(result, ensure_ascii=False)


SETTABLE_TYPES = ("drop_down", "labels", "short_text", "text", "url", "email", "phone",
                  "number", "checkbox")
CHECKBOX_ON = ("true", "1")
TEXT_TYPES = ("short_text", "text", "url", "email", "phone")


def _pick_option(field: dict, wanted: str) -> tuple[str | None, str]:
    """Resolve an option id or name (case-insensitive) to the option id; (None, reason) if not."""
    key = wanted.strip().lower()
    by_id = [o for o in _options(field) if str(o.get("id", "")).lower() == key]
    if by_id:
        return str(by_id[0]["id"]), ""
    by_name = [o for o in _options(field) if _option_name(o).strip().lower() == key]
    if len(by_name) == 1:
        return str(by_name[0]["id"]), ""
    if by_name:
        return None, f"'{wanted}' matches {len(by_name)} options; pass the option id"
    return None, f"'{wanted}' is not an option of this field (get_custom_fields lists them)"


def _field_payload(field: dict, value) -> tuple[Any, str]:
    """Check value against the field type; return (what to send, error)."""
    kind = field.get("type")
    if kind not in SETTABLE_TYPES:
        return None, (f"set_custom_field does not handle '{kind}' fields; it handles "
                      + ", ".join(SETTABLE_TYPES))
    if kind == "drop_down":
        if not isinstance(value, str) or not value.strip():
            return None, "a drop_down value must be an option name or id"
        return _pick_option(field, value)
    if kind == "labels":
        if isinstance(value, str):
            value = [value]
        if (not isinstance(value, list) or not value
                or not all(isinstance(v, str) and v.strip() for v in value)):
            return None, "a labels value must be a list of option names or ids"
        ids = []
        for v in value:
            oid, why = _pick_option(field, v)
            if oid is None:
                return None, why
            if oid not in ids:
                ids.append(oid)
        return ids, ""
    if kind in TEXT_TYPES:
        if not isinstance(value, str) or not value.strip():
            return None, f"a {kind} value must be a non-empty string (clear_custom_field empties it)"
        return value, ""
    if kind == "number":
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or (isinstance(value, float) and not math.isfinite(value))):
            return None, "a number value must be a number"
        return value, ""
    if not isinstance(value, bool):  # checkbox
        return None, "a checkbox value must be true or false"
    return value, ""


def _same_value(field: dict, sent) -> bool:
    """Does the field's stored value equal what was sent? Reads come back in other shapes."""
    kind, got = field.get("type"), field.get("value")
    if not _has_value(got):
        return kind == "checkbox" and sent is False
    if kind == "drop_down":
        opt = _selected_option(field, got)
        return opt is not None and str(opt["id"]).lower() == str(sent).lower()
    if kind == "labels":
        stored = got if isinstance(got, list) else [got]
        ids = {str(v.get("id") if isinstance(v, dict) else v).lower() for v in stored}
        return ids == {s.lower() for s in sent}
    if kind == "number":  # stored as a string; Decimal keeps big ints exact
        try:
            return Decimal(str(got)) == Decimal(str(sent))
        except (InvalidOperation, ValueError):
            return False
    if kind == "checkbox":
        return (str(got).lower() in CHECKBOX_ON) == sent
    return got == sent


@toolset("fields")
def set_custom_field(task_id: str, field_id: str,
                     value: StrictStr | StrictBool | StrictInt | StrictFloat | list[StrictStr]) -> str:
    """Set a custom field on a task, then read the task back to verify it.
    value by field type: drop_down = an option name or id; labels = a list of option names or
    ids (replaces the current labels); short_text, text, url, email, phone = a string; number = a
    number; checkbox = true or false. Option ids win over names; names match case-insensitively
    with surrounding spaces ignored, and a name two options share is refused (pass the id).
    Other field types (currency included) are refused.
    The task is read first: a field not on the task is refused and nothing is written, and the
    result keeps the previous value (and, for dropdowns, the previous option) so it can be put
    back. To empty a field use clear_custom_field. task_id: custom id (ABC-123) or short id.
    field_id: the field's uuid (get_custom_fields lists fields and options). This writes to ClickUp."""
    fid = (field_id or "").strip().lower()
    if not FIELD_ID_RE.match(fid):
        return json.dumps({"error": f"field_id must be a custom field uuid, got '{field_id}'"})
    try:
        path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    read_err, before = _read_task(task_id)
    if read_err:
        return read_err
    field = _find_field(before, fid)
    task = before.get("custom_id") or before.get("id")
    if field is None:
        return json.dumps({"error": "field_not_on_task", "task": task, "field_id": fid,
                           "detail": "the field is not on this task; nothing was set"})
    payload, why = _field_payload(field, value)
    if why:
        return json.dumps({"error": why, "task": task, "field_id": fid, "field": field.get("name"),
                           "type": field.get("type")}, ensure_ascii=False)
    previous = field.get("value")
    result = {"ok": True, "task": task, "field_id": fid, "field": field.get("name"),
              "type": field.get("type"), "previous_value": previous}
    if field.get("type") == "drop_down":
        result["previous_option"] = _selected_option(field, previous) if _has_value(previous) else None
    if _same_value(field, payload):
        result.update({"value": previous, "verified": True, "detail": "already set; nothing sent"})
        return json.dumps(result, ensure_ascii=False)

    status, data = _api("POST", f"{path}/field/{fid}", params=params, body={"value": payload})
    if status != 200 or data.get("err"):
        return json.dumps({**json.loads(_err(status, data)), "task": task, "field_id": fid},
                          ensure_ascii=False)
    read_err, after = _read_task(task_id)
    if read_err:
        result.update({"write_status": status, "read_back_error": json.loads(read_err)})
        return json.dumps(result, ensure_ascii=False)
    field = _find_field(after, fid)
    if field is None:
        result.update({"verified": False, "detail": "field not found on the task after the write"})
        return json.dumps(result, ensure_ascii=False)
    result.update({"value": field.get("value"), "verified": _same_value(field, payload)})
    if field.get("type") == "drop_down":
        result["option"] = _selected_option(field, field.get("value"))
    return json.dumps(result, ensure_ascii=False)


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
    read_err, data = _read_task(task_id)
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
        task_path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    content, problem = _read_checked(real, checked)
    if problem:
        return json.dumps({"error": problem})
    status, data = _api("POST", f"{task_path}/attachment", params=params,
                        files={"attachment": (name, content)}, timeout=UPLOAD_TIMEOUT)
    if status != 200 or data.get("err"):
        return _err(status, data)
    if not data.get("id"):
        return json.dumps({"error": "no_attachment_id", "status": status,
                           "detail": "ClickUp answered without an attachment id; the upload may "
                                     "have landed, check the task before retrying"})
    result = {"ok": True, "attachment_id": data["id"], "title": _safe_name(data.get("title") or name),
              "url": data.get("url"), "size_bytes": len(content)}
    read_err, read_data = _read_task(task_id)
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
        status, data = _api("GET", "/user")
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
        status, data = _api_retry("GET", f"/list/{list_id}/task", params={
            "include_closed": "true", "subtasks": "true", "include_timl": "true", "page": str(page)})
        if status != 200 or data.get("err"):
            return _err(status, data), {}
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
        path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    read_err, task = _read_task(task_id)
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
    status, data = _api_retry("PUT", path, params=params, body=body)
    if status != 200 or data.get("err"):
        return _err(status, data)

    result = {"ok": True, "task": name, "timezone": str(tz)}
    status, after_task = _api_retry("GET", path, params=params)
    if status != 200 or after_task.get("err"):
        result["read_back_error"] = json.loads(_err(status, after_task))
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
        status, data = _api_retry("PUT", f"/task/{tid}", body=_restore_body(before[tid], now[tid]))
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
    return {int(m["id"]): m["username"] for m in _workspace_members()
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
        path, params = _task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    wanted = {int(m) for m in MENTION_RE.findall(text)}
    names: dict[int, str] = {}
    if wanted:
        try:
            names = _member_names()
            if wanted - set(names):  # maybe a new member: refresh the cached list once
                _member_cache.clear()
                names = _member_names()
        except _ApiError as exc:
            return _err(exc.status, exc.data)
        except ValueError as exc:
            return json.dumps({"error": str(exc)})
        unknown = sorted(wanted - set(names))
        if unknown:
            return json.dumps({"error": "not a workspace member with a username; nothing was "
                                        "posted (find_member gives the ids)", "user_ids": unknown})
    blocks, mentions = _comment_blocks(text, names)
    body = {"comment": blocks, "notify_all": notify_all}
    status, data = _api("POST", f"{path}/comment", params=params, body=body)
    if status != 200 or data.get("err"):
        return _err(status, data)
    comment_id = str(data.get("id") or "")
    result = {"ok": True, "comment_id": comment_id or None, "mentions": mentions}
    if not comment_id:
        result.update({"verified": False, "detail": "ClickUp answered without a comment id"})
        return json.dumps(result, ensure_ascii=False)
    status, read = _api_retry("GET", f"{path}/comment", params=params)
    if status != 200 or read.get("err"):
        result["read_back_error"] = json.loads(_err(status, read))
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
