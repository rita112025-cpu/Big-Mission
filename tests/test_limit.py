import os
import sys
import tempfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ["MISSION_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(ROOT / "backend"))
import app as service

BASE = "http://127.0.0.1:8000"


@pytest.fixture
def c():
    with TestClient(service.app, base_url=BASE, headers={"Origin": BASE}) as client:
        assert until(lambda: not service.pending), "a previous test left a run active"
        yield client
        for run_id in list(service.running):
            client.post(f"/api/runs/{run_id}/cancel")
        assert until(lambda: not service.pending)


def until(check, seconds=8):
    end = time.time() + seconds
    while time.time() < end:
        if value := check():
            return value
        time.sleep(0.05)
    return check()


def make(c, script="slow.py", **extra):
    data = dict(name=script, kind="python", target=str(ROOT / "examples" / script), cwd=str(ROOT), args=[], env={},
                timeout=30, retries=0, enabled=True, schedule_kind="none", schedule_value=None)
    data.update(extra)
    r = c.post("/api/tasks", json=data)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def run(c, task_id):
    return c.post(f"/api/tasks/{task_id}/run")


def state(c, run_id):
    return c.get("/api/runs/" + run_id).json()["state"]


def start_running(c, task_id):
    r = run(c, task_id)
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    assert until(lambda: state(c, run_id) == "running")  # now in both pending and running
    return run_id


@pytest.mark.parametrize("limit", [1, 2])
def test_exactly_limit_tasks_run_together(c, monkeypatch, limit):
    monkeypatch.setattr(service, "MAX_ACTIVE", limit)
    for _ in range(limit):
        start_running(c, make(c))
    assert len(service.running) == limit
    extra = run(c, make(c))
    assert extra.status_code == 429, extra.text


def test_same_task_is_still_refused_with_409(c, monkeypatch):
    monkeypatch.setattr(service, "MAX_ACTIVE", 2)
    task_id = make(c)
    start_running(c, task_id)
    assert run(c, task_id).status_code == 409


@pytest.mark.parametrize("how", ["success", "exit_code", "exception", "cancel"])
def test_slot_is_released(c, monkeypatch, how):
    monkeypatch.setattr(service, "MAX_ACTIVE", 2)
    start_running(c, make(c))  # occupies one of the two slots throughout
    task_id = make(c, {"exit_code": "failure.py", "cancel": "slow.py"}.get(how, "success.py"))
    if how == "exception":
        with service.conn() as db:
            db.execute("UPDATE tasks SET cwd=? WHERE id=?", (str(ROOT / "no-such-folder"), task_id))
    r = run(c, task_id)
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    if how == "cancel":
        assert until(lambda: state(c, run_id) == "running")
        assert c.post(f"/api/runs/{run_id}/cancel").status_code == 200
    expected = {"success": "success", "exit_code": "failed", "exception": "failed", "cancel": "cancelled"}[how]
    assert until(lambda: state(c, run_id) == expected), state(c, run_id)
    assert until(lambda: len(service.pending) == 1)
    start_running(c, make(c))


def test_slot_is_released_when_a_run_cannot_be_recorded(c, monkeypatch):
    task_id = make(c, "success.py")
    row = service.read_task(task_id)

    def broken():
        raise RuntimeError("database unavailable")

    with monkeypatch.context() as m:
        m.setattr(service, "conn", broken)
        with pytest.raises(RuntimeError):
            service.start_run(row)
    leaked = set(service.pending)
    service.pending.discard(task_id)  # keep the leak from spilling into other tests
    assert leaked == set()


@pytest.mark.parametrize("limit", [1, 2])
def test_once_task_catches_up_when_a_slot_frees(c, monkeypatch, limit):
    monkeypatch.setattr(service, "MAX_ACTIVE", limit)
    blockers = [start_running(c, make(c)) for _ in range(limit)]
    once = make(c, "success.py", schedule_kind="once", schedule_value="2099-01-01T00:00:00+08:00")
    with service.conn() as db:
        db.execute("UPDATE tasks SET next_at=? WHERE id=?", (service.iso(service.now()), once))

    def states():
        return sorted(r["state"] for r in c.get("/api/runs").json() if r["task_id"] == once)

    assert until(lambda: states() == ["skipped"]), states()
    time.sleep(1.5)
    assert states() == ["skipped"]
    assert c.post(f"/api/runs/{blockers[0]}/cancel").status_code == 200
    assert until(lambda: states() == ["skipped", "success"]), states()
