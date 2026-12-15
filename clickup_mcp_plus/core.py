"""Shared ClickUp REST plumbing: token, HTTP wrapper, workspace and task ids, errors."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse

import requests

API = "https://api.clickup.com/api/v2"
CUSTOM_ID_RE = re.compile(r"^[A-Za-z]{2,10}-\d+$")
SHORT_ID_RE = re.compile(r"^[a-z0-9]{7,12}$", re.IGNORECASE)


_team_id_cache: str | None = None
_last_headers: dict[str, str] = {}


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


RATE_LIMIT_MAX_WAIT = 30.0


def _rate_limit_wait() -> float:
    """Seconds until X-RateLimit-Reset (a unix timestamp) from the last response."""
    reset = _last_headers.get("x-ratelimit-reset")
    try:
        wait = float(reset) - time.time()
    except (TypeError, ValueError):
        wait = RATE_LIMIT_MAX_WAIT
    return min(max(wait, 1.0), RATE_LIMIT_MAX_WAIT)


def _api_retry(method: str, path: str, params: dict[str, str] | None = None,
               body: dict | None = None) -> tuple[int, dict]:
    """_api, but on HTTP 429 wait for the rate-limit reset and retry once."""
    status, data = _api(method, path, params=params, body=body)
    if status == 429:
        time.sleep(_rate_limit_wait())
        status, data = _api(method, path, params=params, body=body)
    return status, data
