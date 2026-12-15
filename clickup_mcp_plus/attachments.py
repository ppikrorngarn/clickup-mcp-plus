"""Attachments: upload a local file to a task, with a directory allowlist."""

from __future__ import annotations

import json
import os
import stat

from clickup_mcp_plus import core
from clickup_mcp_plus.toolsets import toolset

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
