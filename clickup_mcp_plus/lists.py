"""Task lists: show every list a task is on, home list and added lists merged."""

from __future__ import annotations

import json

from clickup_mcp_plus import core
from clickup_mcp_plus.toolsets import toolset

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
