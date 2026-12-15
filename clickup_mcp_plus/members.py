"""Member lookup: find workspace members by name, nickname, email or initials."""

from __future__ import annotations

import json
import re
import time
import unicodedata
from typing import Annotated

from pydantic import Field

from clickup_mcp_plus import core
from clickup_mcp_plus.toolsets import toolset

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
    team_id = core._known_team_id()
    cached = _member_cache.get(team_id) if team_id else None
    if cached and time.monotonic() - cached[0] < MEMBER_CACHE_TTL:
        return cached[1]
    status, data = core._api("GET", "/team")
    if status != 200 or data.get("err"):
        raise _ApiError(status, data)
    team_id = team_id or core._team_id_from(data)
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
        return core._err(exc.status, exc.data)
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
