"""Sprint Points: read, set and bulk-set ClickUp's native points estimate."""

from __future__ import annotations

import json
import math
import time
from typing import Annotated, Any

from pydantic import Field

from clickup_mcp_plus import core
from clickup_mcp_plus.toolsets import toolset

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
        path, params = core._task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    status, data = core._api_retry("PUT", path, params=params, body={"points": points})
    if status != 200 or data.get("err"):
        return core._err(status, data)
    read_err, read_data = core._read_task(task_id)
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
    read_err, read_data = core._read_task(task_id)
    if read_err:
        return read_err
    return json.dumps(
        {"task": read_data.get("custom_id") or read_data.get("id"),
         "points": _points_of(read_data),
         "status": (read_data.get("status") or {}).get("status", "")},
        ensure_ascii=False,
    )


BULK_MAX_ITEMS = 20        # about 26 s per call: stays inside typical MCP client tool timeouts
BULK_ITEM_INTERVAL = 1.3   # seconds per item (one PUT + one GET): about 92 req/min, under 100


def _dedup_key(tid: str) -> str:
    """Custom ids are case-insensitive (abc-1 is ABC-1); short ids are sent exactly as given."""
    return tid.upper() if core.CUSTOM_ID_RE.match(tid) else tid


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
        if not (core.CUSTOM_ID_RE.match(tid) or core.SHORT_ID_RE.match(tid)):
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
        skip = stop_reason or (lookup_failed and core.CUSTOM_ID_RE.match(task_id))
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
            path, params = core._task_path(task_id)
        except ValueError as exc:
            # Only a failed workspace lookup gets here (ids were validated). It would fail the
            # same way for every remaining custom id, but short ids need no workspace.
            result["error"] = {"error": "workspace_lookup", "detail": str(exc), "stage": "lookup"}
            lookup_failed = True
            continue
        for stage, method, body in (("write", "PUT", {"points": points}), ("read_back", "GET", None)):
            status, data = core._api_retry(method, path, params=params, body=body)
            if status != 200 or data.get("err"):
                if status == 429:
                    stop_reason = "rate limit still reached"
                result["error"] = {**json.loads(core._err(status, data)), "stage": stage}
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
