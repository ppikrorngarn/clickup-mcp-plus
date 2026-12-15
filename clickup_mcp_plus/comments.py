"""Comments: post a task comment with @mentions that notify, then verify them."""

from __future__ import annotations

import json
import re
from typing import Annotated

from pydantic import Field

from clickup_mcp_plus import core, members
from clickup_mcp_plus.toolsets import toolset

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
