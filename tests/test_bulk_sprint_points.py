import json

import pytest

import server


class FakeApi:
    """Records every _api call and serves points from an in-memory store."""

    def __init__(self, points=None, fail_put=None, rate_limit_puts=0):
        self.calls = []
        self.points = dict(points or {})
        self.fail_put = set(fail_put or ())
        self.rate_limit_puts = rate_limit_puts

    def __call__(self, method, path, params=None, body=None):
        self.calls.append((method, path, params, body))
        task = path.rsplit("/", 1)[-1]
        if method == "PUT":
            if self.rate_limit_puts:
                self.rate_limit_puts -= 1
                return 429, {"err": "Rate limit reached", "ECODE": "APP_002"}
            if task in self.fail_put:
                return 404, {"err": "Task not found", "ECODE": "ITEM_013"}
            self.points[task] = body["points"]
            return 200, {"id": task}
        if method == "GET":
            return 200, {"id": task.lower(), "custom_id": task,
                         "points": self.points.get(task), "status": {"status": "open"}}
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture
def fake(monkeypatch):
    sleeps = []
    monkeypatch.setattr(server.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(server, "_team_id_cache", "1234567")
    api = FakeApi(points={"ABC-1": 1.0, "ABC-2": 2.0})
    api.sleeps = sleeps
    monkeypatch.setattr(server, "_api", api)
    return api


def run(items):
    return json.loads(server.set_sprint_points_bulk(items))


def test_sets_and_verifies_each_item(fake):
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "abc-2", "points": 0.5}])
    assert out["summary"] == {"ok": True, "verified_count": 2, "failed_count": 0}
    assert [r["task"] for r in out["results"]] == ["ABC-1", "ABC-2"]
    assert [r["points"] for r in out["results"]] == [3, 0.5]
    assert all(r["verified"] and "error" not in r for r in out["results"])
    methods = [c[0] for c in fake.calls]
    assert methods == ["PUT", "GET", "PUT", "GET"]
    assert fake.calls[0][2] == {"custom_task_ids": "true", "team_id": "1234567"}
    assert fake.calls[0][3] == {"points": 3}


def test_short_ids_have_no_custom_params(fake):
    out = run([{"task_id": "86abc1xyz", "points": 5}])
    assert out["summary"]["ok"] is True
    assert fake.calls[0][:3] == ("PUT", "/task/86abc1xyz", {})


@pytest.mark.parametrize("bad", [
    {"task_id": "ABC-1", "points": 0},
    {"task_id": "ABC-1", "points": 41},
    {"task_id": "ABC-1", "points": 1.25},
    {"task_id": "ABC-1", "points": "3"},
    {"task_id": "ABC-1", "points": True},
    {"task_id": "ABC-1"},
    {"task_id": "not a task", "points": 3},
    {"task_id": 123, "points": 3},
    {"points": 3},
    "ABC-1",
])
def test_any_invalid_item_writes_nothing(fake, bad):
    out = run([{"task_id": "ABC-2", "points": 3}, bad])
    assert out["error"] == "validation_failed"
    assert out["written"] == 0
    assert [e["index"] for e in out["errors"]] == [1]
    assert fake.calls == []


def test_duplicate_task_ids_rejected(fake):
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "abc-1", "points": 5}])
    assert out["error"] == "validation_failed"
    assert out["errors"][0]["error"] == "duplicate task_id"
    assert fake.calls == []


def test_reports_all_errors_at_once(fake):
    out = run([{"task_id": "x", "points": 3}, {"task_id": "ABC-1", "points": 99}])
    assert [e["index"] for e in out["errors"]] == [0, 1]
    assert fake.calls == []


def test_empty_and_too_many(fake):
    assert "error" in run([])
    items = [{"task_id": f"ABC-{i}", "points": 1} for i in range(21)]
    out = run(items)
    assert "at most 20" in out["error"]
    assert fake.calls == []


def test_max_items_allowed_and_paced(fake, monkeypatch):
    clock = iter(range(0, 1000))
    monkeypatch.setattr(server.time, "monotonic", lambda: float(next(clock)) * 0.1)
    items = [{"task_id": f"ABC-{i}", "points": 1} for i in range(20)]
    out = run(items)
    assert out["summary"] == {"ok": True, "verified_count": 20, "failed_count": 0}
    assert len(fake.calls) == 40
    # one pause before every item after the first
    assert len(fake.sleeps) == 19
    assert all(0 < s <= server.BULK_ITEM_INTERVAL for s in fake.sleeps)


def test_per_item_failure_does_not_stop_others(fake):
    fake.fail_put = {"ABC-1"}
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "ABC-2", "points": 5}])
    assert out["summary"] == {"ok": False, "verified_count": 1, "failed_count": 1}
    first, second = out["results"]
    assert first["verified"] is False and first["error"]["status"] == 404
    assert second["verified"] is True and second["points"] == 5


def test_unverified_read_back(fake, monkeypatch):
    real = fake.__call__

    def stale(method, path, params=None, body=None):
        status, data = real(method, path, params, body)
        if method == "GET":
            data["points"] = 1.0
        return status, data

    monkeypatch.setattr(server, "_api", stale)
    out = run([{"task_id": "ABC-1", "points": 8}])
    assert out["summary"]["ok"] is False
    assert out["results"][0]["verified"] is False
    assert out["results"][0]["points"] == 1.0


def test_429_waits_for_reset_and_retries_once(fake, monkeypatch):
    fake.rate_limit_puts = 1
    monkeypatch.setattr(server.time, "time", lambda: 1000.0)
    server._last_headers.clear()
    server._last_headers.update({"X-RateLimit-Reset": "1007"})
    out = run([{"task_id": "ABC-1", "points": 3}])
    assert out["summary"]["ok"] is True
    assert [c[0] for c in fake.calls] == ["PUT", "PUT", "GET"]
    assert fake.sleeps == [7.0]
    server._last_headers.clear()


def test_429_twice_stops_remaining_items(fake):
    fake.rate_limit_puts = 2
    server._last_headers.clear()
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "ABC-2", "points": 5}])
    assert out["summary"] == {"ok": False, "verified_count": 0, "failed_count": 2}
    assert out["results"][0]["error"]["status"] == 429
    assert out["results"][1]["error"].startswith("not attempted")
    assert [c[0] for c in fake.calls] == ["PUT", "PUT"]
    # no reset header: falls back to the capped wait
    assert fake.sleeps[0] == server.RATE_LIMIT_MAX_WAIT


def test_api_records_rate_limit_headers(monkeypatch):
    class Resp:
        status_code = 429
        headers = {"X-RateLimit-Reset": "2000"}

        def json(self):
            return {"err": "Rate limit reached"}

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setattr(server.requests, "request", lambda *a, **k: Resp())
    monkeypatch.setattr(server.time, "time", lambda: 1990.0)
    status, _ = server._api("PUT", "/task/86abc1xyz", body={"points": 1})
    assert status == 429
    assert server._rate_limit_wait() == 10.0
    server._last_headers.clear()


def test_single_set_sprint_points_unchanged(fake):
    out = json.loads(server.set_sprint_points("ABC-1", 2.5))
    assert out["verified"] is True and out["points"] == 2.5
    assert json.loads(server.set_sprint_points("ABC-1", 0))["error"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_points_rejected_in_bulk(fake, bad):
    out = run([{"task_id": "ABC-1", "points": bad}])
    assert out["error"] == "validation_failed"
    assert fake.calls == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True])
def test_non_finite_points_rejected_in_single(fake, bad):
    out = json.loads(server.set_sprint_points("ABC-1", bad))
    assert "0.5 to 40" in out["error"]
    assert fake.calls == []


def test_read_back_error_is_reported_per_item(fake_api):
    fake_api.on("PUT", "/task/86abc1xyz", (200, {}))
    fake_api.on("GET", "/task/86abc1xyz", (500, {"err": "Internal error"}))
    out = run([{"task_id": "86abc1xyz", "points": 2}])
    result = out["results"][0]
    assert result["verified"] is False and result["error"]["read_back"]["status"] == 500
    assert out["summary"] == {"ok": False, "verified_count": 0, "failed_count": 1}
