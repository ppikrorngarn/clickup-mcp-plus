"""Checklists: list, create, update and delete checklists and their items."""

from __future__ import annotations

import json
import math
import re
from typing import Annotated

from pydantic import Field

from clickup_mcp_plus import core
from clickup_mcp_plus.toolsets import toolset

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
    read_err, read_data = core._read_task(task_id)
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
        path, params = core._task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    status, data = core._api("POST", f"{path}/checklist", params=params, body={"name": name})
    checklist_id = str((data.get("checklist") or {}).get("id") or "").lower() or None
    if status != 200 or data.get("err") or not checklist_id:
        return core._err(status, data)

    item_ids: list[str] = []
    for item in items:
        before = {str(i.get("id")).lower() for i in (data.get("checklist") or {}).get("items") or []}
        status, data = core._api("POST", f"/checklist/{checklist_id}/checklist_item", body={"name": item})
        if status != 200 or data.get("err"):
            return json.dumps({"ok": False, "checklist_id": checklist_id, "item_ids": item_ids,
                               "failed_item": item, **json.loads(core._err(status, data))},
                              ensure_ascii=False)
        added = [i for i in (data.get("checklist") or {}).get("items") or []
                 if str(i.get("id")).lower() not in before and i.get("name") == item]
        item_ids.append(str(added[-1]["id"]).lower() if added else None)

    read_err, read_data = core._read_task(task_id)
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
    read_err, read_data = core._read_task(task_id)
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
    status, data = core._api("PUT", f"/checklist/{cid}/checklist_item/{iid}", body=body)
    if status != 200 or data.get("err"):
        return core._err(status, data)

    checklist = (_checklists_of({"checklists": [data.get("checklist") or {}]}) or [None])[0]
    source = "update_response"
    if task_id:
        read_err, read_data = core._read_task(task_id)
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
    status, data = core._api("DELETE", f"/checklist/{cid}/checklist_item/{iid}")
    if status != 200 or data.get("err"):
        return core._err(status, data)
    if not task_id:
        return json.dumps({"ok": True, "checklist_id": cid, "item_id": iid, "verified": None})
    read_err, read_data = core._read_task(task_id)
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
    status, data = core._api("DELETE", f"/checklist/{cid}")
    if status != 200 or data.get("err"):
        return core._err(status, data)
    if not task_id:
        return json.dumps({"ok": True, "checklist_id": cid, "verified": None})
    read_err, read_data = core._read_task(task_id)
    if read_err:
        return json.dumps({"ok": True, "write_status": status,
                           "read_back_error": json.loads(read_err)})
    gone = _find_checklist(_checklists_of(read_data), cid) is None
    return json.dumps({"ok": True, "checklist_id": cid, "verified": gone})
