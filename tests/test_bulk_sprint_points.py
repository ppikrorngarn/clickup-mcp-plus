import json

import pytest

import server
from clickup_mcp_plus import core, points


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
    monkeypatch.setattr(points.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(core, "_team_id_cache", "1234567")
    api = FakeApi(points={"ABC-1": 1.0, "ABC-2": 2.0})
    api.sleeps = sleeps
    monkeypatch.setattr(core, "_api", api)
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
    assert out["errors"] == [{"index": 1, "task_id": "abc-1", "error": "duplicate task_id"}]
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
    monkeypatch.setattr(points.time, "monotonic", lambda: float(next(clock)) * 0.1)
    items = [{"task_id": f"ABC-{i}", "points": 1} for i in range(20)]
    out = run(items)
    assert out["summary"] == {"ok": True, "verified_count": 20, "failed_count": 0}
    assert len(fake.calls) == 40
    # one pause before every item after the first
    assert len(fake.sleeps) == 19
    # the clock advances 0.1 s between items, so pacing sleeps only the remainder
    assert fake.sleeps == pytest.approx([points.BULK_ITEM_INTERVAL - 0.1] * 19)


def test_per_item_failure_does_not_stop_others(fake):
    fake.fail_put = {"ABC-1"}
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "ABC-2", "points": 5}])
    assert out["summary"] == {"ok": False, "verified_count": 1, "failed_count": 1}
    first, second = out["results"]
    assert first["verified"] is False
    assert first["error"]["status"] == 404 and first["error"]["stage"] == "write"
    assert second["verified"] is True and second["points"] == 5


def test_unverified_read_back(fake, monkeypatch):
    real = fake.__call__

    def stale(method, path, params=None, body=None):
        status, data = real(method, path, params, body)
        if method == "GET":
            data["points"] = 1.0
        return status, data

    monkeypatch.setattr(core, "_api", stale)
    out = run([{"task_id": "ABC-1", "points": 8}])
    assert out["summary"]["ok"] is False
    assert out["results"][0]["verified"] is False
    assert out["results"][0]["points"] == 1.0


def test_429_waits_for_reset_and_retries_once(fake, monkeypatch):
    fake.rate_limit_puts = 1
    monkeypatch.setattr(points.time, "time", lambda: 1000.0)
    core._last_headers.update({"x-ratelimit-reset": "1007"})
    out = run([{"task_id": "ABC-1", "points": 3}])
    assert out["summary"]["ok"] is True
    assert [c[0] for c in fake.calls] == ["PUT", "PUT", "GET"]
    assert fake.sleeps == [7.0]


def test_429_twice_stops_remaining_items(fake):
    fake.rate_limit_puts = 2
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "ABC-2", "points": 5}])
    assert out["summary"] == {"ok": False, "verified_count": 0, "failed_count": 2}
    assert out["results"][0]["error"]["status"] == 429
    assert out["results"][1]["error"] == {"error": "not_attempted", "stage": "skipped",
                                          "detail": "rate limit still reached"}
    assert [c[0] for c in fake.calls] == ["PUT", "PUT"]
    # no reset header: falls back to the capped wait
    assert fake.sleeps[0] == core.RATE_LIMIT_MAX_WAIT


def test_api_records_rate_limit_headers(monkeypatch):
    class Resp:
        status_code = 429
        headers = {"X-RateLimit-Reset": "2000"}

        def json(self):
            return {"err": "Rate limit reached"}

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setattr(core.requests, "request", lambda *a, **k: Resp())
    monkeypatch.setattr(points.time, "time", lambda: 1990.0)
    status, _ = server._api("PUT", "/task/86abc1xyz", body={"points": 1})
    assert status == 429
    assert core._rate_limit_wait() == 10.0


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
    assert result["verified"] is False
    assert result["error"]["status"] == 500 and result["error"]["stage"] == "read_back"
    assert out["summary"] == {"ok": False, "verified_count": 0, "failed_count": 1}


def test_item_with_two_problems_gets_one_entry(fake):
    out = run([{"task_id": "bad id", "points": 99}, {"task_id": "ABC-1", "points": 3}])
    assert len(out["errors"]) == 1
    assert out["errors"][0]["index"] == 0
    assert "task_id must be" in out["errors"][0]["error"] and "0.5 to 40" in out["errors"][0]["error"]


@pytest.mark.parametrize("reset, expected", [
    ("1007", 7.0),       # future reset: wait until then
    ("990", 1.0),        # past reset: short minimum wait
    ("5000", 30.0),      # far future: capped
    ("abc", 30.0),       # garbage: capped wait
    (None, 30.0),        # missing: capped wait
])
def test_rate_limit_wait_clamps(monkeypatch, reset, expected):
    monkeypatch.setattr(points.time, "time", lambda: 1000.0)
    if reset is not None:
        core._last_headers["x-ratelimit-reset"] = reset
    assert core._rate_limit_wait() == expected


def test_429_on_read_back_stops_remaining_items(fake, monkeypatch):
    real = fake.__call__

    def limited_get(method, path, params=None, body=None):
        if method == "GET":
            fake.calls.append((method, path, params, body))
            return 429, {"err": "Rate limit reached"}
        return real(method, path, params, body)

    monkeypatch.setattr(core, "_api", limited_get)
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "ABC-2", "points": 5}])
    first, second = out["results"]
    assert first["error"]["status"] == 429 and first["error"]["stage"] == "read_back"
    assert fake.points["ABC-1"] == 3  # the write landed even though the read-back failed
    assert second["error"]["error"] == "not_attempted"
    assert [c[0] for c in fake.calls] == ["PUT", "GET", "GET"]


def test_network_error_is_reported_per_item(fake, monkeypatch):
    real = fake.__call__

    def flaky(method, path, params=None, body=None):
        if path.endswith("ABC-1") and method == "PUT":
            return 0, {"error": "network", "detail": "ConnectionError: connection reset"}
        return real(method, path, params, body)

    monkeypatch.setattr(core, "_api", flaky)
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "ABC-2", "points": 5}])
    first, second = out["results"]
    assert first["error"] == {"error": "network", "status": 0, "stage": "write",
                              "detail": "ConnectionError: connection reset"}
    assert second["verified"] is True
    assert out["summary"] == {"ok": False, "verified_count": 1, "failed_count": 1}


def test_workspace_lookup_failure_stops_remaining_items(fake_api, monkeypatch):
    monkeypatch.setattr(points.time, "sleep", lambda s: None)
    fake_api.on("GET", "/team", (401, {"err": "Token invalid"}))
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "ABC-2", "points": 5}])
    first, second = out["results"]
    assert first["error"]["error"] == "workspace_lookup" and first["error"]["stage"] == "lookup"
    assert "Token invalid" in first["error"]["detail"]
    assert second["error"]["error"] == "not_attempted"
    assert fake_api.calls == [("GET", "/team", None, None)]


def test_network_error_in_workspace_lookup_is_reported(fake, monkeypatch):
    monkeypatch.setattr(core, "_team_id_cache", None)
    real = fake.__call__

    def offline_team(method, path, params=None, body=None):
        if path == "/team":
            return 0, {"error": "network", "detail": "ConnectionError: connection reset"}
        return real(method, path, params, body)

    monkeypatch.setattr(core, "_api", offline_team)
    out = run([{"task_id": "86abc1xyz", "points": 3}, {"task_id": "ABC-1", "points": 5},
               {"task_id": "ABC-2", "points": 5}])
    first, second, third = out["results"]
    assert first["verified"] is True
    assert second["error"] == {"error": "workspace_lookup", "stage": "lookup",
                               "detail": "ConnectionError: connection reset"}
    assert third["error"]["error"] == "not_attempted"


def test_short_ids_still_run_after_a_failed_workspace_lookup(fake, monkeypatch):
    monkeypatch.setattr(core, "_team_id_cache", None)
    real = fake.__call__

    def no_team(method, path, params=None, body=None):
        if path == "/team":
            return 401, {"err": "Token invalid"}
        return real(method, path, params, body)

    monkeypatch.setattr(core, "_api", no_team)
    out = run([{"task_id": "ABC-1", "points": 3}, {"task_id": "86abc1xyz", "points": 2},
               {"task_id": "ABC-2", "points": 5}])
    first, second, third = out["results"]
    assert first["error"]["stage"] == "lookup"
    assert second["verified"] is True
    assert third["error"] == {"error": "not_attempted", "stage": "skipped",
                              "detail": "workspace lookup failed"}


def test_short_ids_are_compared_exactly_custom_ids_without_case(fake):
    out = run([{"task_id": "86abc1xyz", "points": 1}, {"task_id": "86ABC1XYZ", "points": 2}])
    assert "errors" not in out
    assert [c[1] for c in fake.calls if c[0] == "PUT"] == ["/task/86abc1xyz", "/task/86ABC1XYZ"]
    out = run([{"task_id": "abc-1", "points": 1}, {"task_id": "ABC-1", "points": 2}])
    assert out["errors"][0]["error"] == "duplicate task_id"


@pytest.mark.parametrize("name", ["X-RateLimit-Reset", "x-ratelimit-reset", "X-RATELIMIT-RESET"])
def test_rate_limit_header_is_read_in_any_case(monkeypatch, name):
    class Resp:
        status_code = 429
        headers = {name: "1007"}

        def json(self):
            return {"err": "Rate limit reached"}

    monkeypatch.setenv("CLICKUP_API_TOKEN", "pk_test")
    monkeypatch.setattr(core.requests, "request", lambda *a, **k: Resp())
    monkeypatch.setattr(points.time, "time", lambda: 1000.0)
    server._api("PUT", "/task/86abc1xyz", body={"points": 1})
    assert core._rate_limit_wait() == 7.0
