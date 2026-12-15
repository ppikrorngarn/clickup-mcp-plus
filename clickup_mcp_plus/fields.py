"""Custom fields: read a task's fields, clear a value, set a new one."""

from __future__ import annotations

import json
import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import StrictBool, StrictFloat, StrictInt, StrictStr

from clickup_mcp_plus import core
from clickup_mcp_plus.toolsets import toolset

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
    read_err, read_data = core._read_task(task_id)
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
        path, params = core._task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    read_err, before = core._read_task(task_id)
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

    status, data = core._api("DELETE", f"{path}/field/{fid}", params=params)
    if status != 200 or data.get("err"):
        return json.dumps({**json.loads(core._err(status, data)), "task": task, "field_id": fid},
                          ensure_ascii=False)
    read_err, after = core._read_task(task_id)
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
        path, params = core._task_path(task_id)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    read_err, before = core._read_task(task_id)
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

    status, data = core._api("POST", f"{path}/field/{fid}", params=params, body={"value": payload})
    if status != 200 or data.get("err"):
        return json.dumps({**json.loads(core._err(status, data)), "task": task, "field_id": fid},
                          ensure_ascii=False)
    read_err, after = core._read_task(task_id)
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
