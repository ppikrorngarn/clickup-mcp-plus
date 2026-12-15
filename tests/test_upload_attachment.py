"""Offline tests for upload_attachment. No network."""

import json
import os

import pytest

import server
from clickup_mcp_plus import core, attachments

UP = {"id": "att-1.txt", "title": "proof.txt", "url": "https://files.example/att-1.txt"}


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    root = tmp_path / "evidence"
    root.mkdir()
    (root / "proof.txt").write_text("hello")
    monkeypatch.setenv("CLICKUP_UPLOAD_DIRS", str(root))
    return root


@pytest.fixture
def api(monkeypatch):
    calls = []
    responses = {"POST": (200, UP),
                 "GET": (200, {"id": "86abc1xyz", "custom_id": "ABC-1",
                               "attachments": [{"id": "old.png"}, {"id": "att-1.txt"}]})}

    def _api(method, path, params=None, body=None, files=None, timeout=30):
        sent = None
        if files:
            sent = files["attachment"]
        calls.append((method, path, params, sent, timeout))
        return responses[method]

    monkeypatch.setattr(core, "_api", _api)
    return calls, responses


def test_uploads_then_verifies(upload_dir, api):
    calls, _ = api
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert out == {"ok": True, "attachment_id": "att-1.txt", "title": "proof.txt",
                   "url": UP["url"], "size_bytes": 5, "task": "ABC-1", "verified": True}
    assert calls[0] == ("POST", "/task/86abc1xyz/attachment", {}, ("proof.txt", b"hello"),
                        attachments.UPLOAD_TIMEOUT)
    assert calls[1][0] == "GET"


def test_custom_filename_and_custom_id(upload_dir, api, monkeypatch):
    monkeypatch.setenv("CLICKUP_TEAM_ID", "123")
    calls, _ = api
    server.upload_attachment("abc-1", str(upload_dir / "proof.txt"), filename=" Login proof.txt ")
    assert calls[0][1:4] == ("/task/ABC-1/attachment", {"custom_task_ids": "true", "team_id": "123"},
                             ("Login proof.txt", b"hello"))


def test_not_verified_when_attachment_missing_after_upload(upload_dir, api):
    _, responses = api
    responses["GET"] = (200, {"id": "86abc1xyz", "attachments": [{"id": "old.png"}]})
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert out["ok"] is True and out["verified"] is False


def test_read_back_failure_keeps_the_upload(upload_dir, api):
    _, responses = api
    responses["GET"] = (0, {"error": "network", "detail": "ConnectionError: reset"})
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert out["ok"] is True and out["attachment_id"] == "att-1.txt" and "verified" not in out
    assert out["read_back_error"]["error"] == "network"


def test_upload_error_is_reported(upload_dir, api):
    calls, responses = api
    responses["POST"] = (413, {"err": "File too large", "ECODE": "ATTCH_001"})
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert out == {"error": "ATTCH_001", "status": 413, "detail": "File too large"}
    assert [c[0] for c in calls] == ["POST"]


def test_response_without_id_is_flagged(upload_dir, api):
    _, responses = api
    responses["POST"] = (200, {})
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert out["error"] == "no_attachment_id"


def test_refused_when_upload_dirs_unset(tmp_path, api, monkeypatch):
    monkeypatch.delenv("CLICKUP_UPLOAD_DIRS", raising=False)
    (tmp_path / "f.txt").write_text("x")
    out = json.loads(server.upload_attachment("86abc1xyz", str(tmp_path / "f.txt")))
    assert out["error"].startswith("uploads are off") and api[0] == []


@pytest.mark.parametrize("rel", ["../outside.txt", ".env", ".git/config", "sub/.secret",
                                 "missing.txt", "sub", "empty.txt"])
def test_refused_paths_make_no_request(upload_dir, api, rel):
    (upload_dir.parent / "outside.txt").write_text("x")
    (upload_dir / ".env").write_text("CLICKUP_API_TOKEN=pk_x")
    (upload_dir / ".git").mkdir()
    (upload_dir / ".git" / "config").write_text("x")
    (upload_dir / "sub").mkdir()
    (upload_dir / "sub" / ".secret").write_text("x")
    (upload_dir / "empty.txt").write_text("")
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / rel)))
    assert "error" in out and api[0] == []


def test_symlink_out_of_the_upload_dir_is_refused(upload_dir, api, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("x")
    os.symlink(secret, upload_dir / "link.txt")
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "link.txt")))
    assert "outside CLICKUP_UPLOAD_DIRS" in out["error"] and api[0] == []


def test_prefix_sibling_dir_is_not_inside(upload_dir, api):
    sibling = upload_dir.parent / "evidence-other"
    sibling.mkdir()
    (sibling / "f.txt").write_text("x")
    out = json.loads(server.upload_attachment("86abc1xyz", str(sibling / "f.txt")))
    assert "outside" in out["error"] and api[0] == []


def test_second_upload_dir_and_tilde(tmp_path, api, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    (b / "f.txt").write_text("x")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLICKUP_UPLOAD_DIRS", os.pathsep.join([str(a), "~/b"]))
    out = json.loads(server.upload_attachment("86abc1xyz", "~/b/f.txt"))
    assert out["verified"] is True


def test_too_large_is_refused(upload_dir, api, monkeypatch):
    monkeypatch.setattr(attachments, "UPLOAD_MAX_BYTES", 4)
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert "larger" in out["error"] and api[0] == []


@pytest.mark.parametrize("name", ["a/b.txt", "a\\b.txt"])
def test_filename_with_separator_is_refused(upload_dir, api, name):
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt"), name))
    assert "separator" in out["error"] and api[0] == []


def test_invalid_task_id_makes_no_request(upload_dir, api):
    out = json.loads(server.upload_attachment("../x", str(upload_dir / "proof.txt")))
    assert "Unrecognised task id" in out["error"] and api[0] == []


def test_api_sends_multipart_without_json_content_type(monkeypatch):
    seen = {}

    class Resp:
        status_code, headers = 200, {}

        def json(self):
            return UP

    def request(method, url, headers, params, json, timeout, **extra):
        seen.update(headers=headers, json=json, timeout=timeout, files=extra.get("files"))
        return Resp()

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setattr(core.requests, "request", request)
    core._api("POST", "/task/x/attachment", files={"attachment": ("a.txt", b"x")}, timeout=(1, 2))
    assert "Content-Type" not in seen["headers"] and seen["headers"]["Authorization"] == "pk_test"
    assert seen["files"] == {"attachment": ("a.txt", b"x")} and seen["timeout"] == (1, 2)


def test_symlinked_dir_to_outside_is_refused(upload_dir, api, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x")
    os.symlink(outside, upload_dir / "linked")
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "linked" / "secret.txt")))
    assert "outside" in out["error"] and api[0] == []


def test_symlinked_root_and_hidden_root_are_allowed(tmp_path, api, monkeypatch):
    real_root = tmp_path / ".evidence"
    real_root.mkdir()
    (real_root / "f.txt").write_text("x")
    os.symlink(real_root, tmp_path / "evidence-link")
    monkeypatch.setenv("CLICKUP_UPLOAD_DIRS", f"{os.pathsep}{tmp_path / 'evidence-link'}{os.pathsep}")
    out = json.loads(server.upload_attachment("86abc1xyz", str(tmp_path / "evidence-link" / "f.txt")))
    assert out["verified"] is True


def test_filesystem_root_is_not_an_upload_dir(api, monkeypatch, tmp_path):
    (tmp_path / "f.txt").write_text("x")
    monkeypatch.setenv("CLICKUP_UPLOAD_DIRS", os.path.abspath(os.sep))
    out = json.loads(server.upload_attachment("86abc1xyz", str(tmp_path / "f.txt")))
    assert out["error"].startswith("uploads are off") and api[0] == []


def test_fifo_is_refused(upload_dir, api):
    os.mkfifo(upload_dir / "pipe")
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "pipe")))
    assert "not a regular file" in out["error"] and api[0] == []


def test_nul_in_path_is_a_json_error(upload_dir, api):
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt") + "\0x"))
    assert "NUL" in out["error"] and api[0] == []


def test_file_swapped_after_the_check_is_refused(upload_dir, api, monkeypatch, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    real_check = attachments._upload_source

    def check_then_swap(path):
        result = real_check(path)
        os.remove(upload_dir / "proof.txt")
        os.symlink(secret, upload_dir / "proof.txt")
        return result

    monkeypatch.setattr(attachments, "_upload_source", check_then_swap)
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert "error" in out and api[0] == []


def test_file_replaced_by_another_file_is_refused(upload_dir, api, monkeypatch):
    real_check = attachments._upload_source

    def check_then_replace(path):
        result = real_check(path)
        # Rename, not remove: a removed file's inode number can be reused at once (Linux).
        os.rename(upload_dir / "proof.txt", upload_dir / "proof.old")
        (upload_dir / "proof.txt").write_text("other")
        return result

    monkeypatch.setattr(attachments, "_upload_source", check_then_replace)
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert "changed after it was checked" in out["error"] and api[0] == []


def test_growth_past_the_cap_is_refused_and_size_is_bytes_sent(upload_dir, api, monkeypatch):
    real_check = attachments._upload_source

    def check_then_grow(path):
        result = real_check(path)
        with open(upload_dir / "proof.txt", "a") as fh:
            fh.write("!" * 10)
        return result

    monkeypatch.setattr(attachments, "_upload_source", check_then_grow)
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert out["size_bytes"] == 15 and api[0][0][3] == ("proof.txt", b"hello" + b"!" * 10)
    monkeypatch.setattr(attachments, "UPLOAD_MAX_BYTES", 20)
    out = json.loads(server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt")))
    assert "grew past" in out["error"]


def test_undecodable_filename_is_made_safe(upload_dir, api):
    out = server.upload_attachment("86abc1xyz", str(upload_dir / "proof.txt"), "bad\udcffname.txt")
    out.encode("utf-8")  # must not raise
    assert api[0][0][3][0] == "bad�name.txt"
