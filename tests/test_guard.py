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
EVIL = "https://evil.example"


def client(base=BASE):
    return TestClient(service.app, base_url=base, headers={"Origin": base})


def task(script="success.py", **extra):
    data = dict(name=script, kind="python", target=str(ROOT / "examples" / script), cwd=str(ROOT), args=[], env={},
                timeout=30, retries=0, enabled=True, schedule_kind="none", schedule_value=None)
    data.update(extra)
    return data


def make(c, script="success.py", **extra):
    r = c.post("/api/tasks", json=task(script, **extra))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def runs_of(c, task_id):
    return [r for r in c.get("/api/runs").json() if r["task_id"] == task_id]


def until(check, seconds=6):
    end = time.time() + seconds
    while time.time() < end:
        if value := check():
            return value
        time.sleep(0.1)
    return check()


def make_due(task_id):
    with service.conn() as db:
        db.execute("UPDATE tasks SET next_at=? WHERE id=?", (service.iso(service.now()), task_id))


def task_row(c, task_id):
    return next(t for t in c.get("/api/tasks").json() if t["id"] == task_id)


def stop(c, task_id):
    for r in runs_of(c, task_id):
        if r["state"] in ("queued", "running"):
            c.post("/api/runs/" + r["id"] + "/cancel", headers={"Content-Type": "application/json"})
    assert until(lambda: all(r["state"] not in ("queued", "running") for r in runs_of(c, task_id)))


def mutations(task_id):
    return [("POST", "/api/tasks", task()), ("PUT", f"/api/tasks/{task_id}", task()),
            ("POST", f"/api/tasks/{task_id}/copy", None), ("DELETE", f"/api/tasks/{task_id}", None),
            ("POST", f"/api/tasks/{task_id}/run", None), ("POST", "/api/runs/none/cancel", None)]


@pytest.mark.parametrize("origin", [EVIL, "null", "http://127.0.0.1:9999", None])
def test_foreign_or_missing_origin_is_rejected(origin):
    with client() as c:
        task_id = make(c)
        before = len(c.get("/api/tasks").json())
        del c.headers["Origin"]
        headers = {} if origin is None else {"Origin": origin}
        codes = [c.request(m, p, json=body, headers=headers).status_code for m, p, body in mutations(task_id)]
        assert codes == [403] * 6
        assert len(c.get("/api/tasks").json()) == before
        assert runs_of(c, task_id) == []


def test_reported_attack_without_content_type():
    with client() as c:
        r = c.post("/api/tasks", content=b'{"name":"x","kind":"http","target":"http://127.0.0.1:1"}',
                   headers={"Origin": EVIL})
        assert r.status_code == 403, (r.status_code, r.text)


@pytest.mark.parametrize("host", ["evil.example:8000", "127.0.0.1:9999", "127.0.0.1", "127.0.0.1.evil.example:8000"])
def test_wrong_host_is_rejected_for_reads_and_writes(host):
    with client() as c:
        for path in ("/api/tasks", "/api/runs", "/api/dashboard", "/api/health"):
            assert c.get(path, headers={"Host": host}).status_code == 403, path
        r = c.post("/api/tasks", json=task(), headers={"Host": host, "Origin": "http://" + host})
        assert r.status_code == 403


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded"])
def test_wrong_content_type_is_rejected(content_type):
    with client() as c:
        headers = {} if content_type is None else {"Content-Type": content_type}
        body = b'{"name":"x","kind":"http","target":"http://127.0.0.1:1"}'
        assert c.post("/api/tasks", content=body, headers=headers).status_code == 415
        assert c.put("/api/tasks/" + make(c), content=body, headers=headers).status_code == 415


UNC = ["\\\\127.0.0.1\\no-such-share\\a.py", "//127.0.0.1/no-such-share/a.py", "\\\\?\\UNC\\127.0.0.1\\s\\a.py"]


@pytest.mark.parametrize("path", UNC)
def test_network_paths_are_rejected(path):
    with client() as c:
        for field in ("target", "cwd"):
            r = c.post("/api/tasks", json=task(**{field: path}))
            assert r.status_code == 422 and "網路路徑" in r.text, (field, r.status_code, r.text)


def test_stored_network_path_is_not_executed():
    with client() as c:
        task_id = make(c)
        with service.conn() as db:
            db.execute("UPDATE tasks SET cwd=? WHERE id=?", (UNC[0], task_id))
        c.post(f"/api/tasks/{task_id}/run", headers={"Content-Type": "application/json"})
        run = until(lambda: next((r for r in runs_of(c, task_id) if r["state"] not in ("queued", "running")), None))
        assert run["state"] == "failed" and "網路路徑" in run["reason"], run


def test_skip_409_is_recorded():
    with client() as c:
        task_id = make(c, "slow.py", schedule_kind="interval", schedule_value="3600")
        assert c.post(f"/api/tasks/{task_id}/run").status_code == 202
        make_due(task_id)
        skipped = until(lambda: [r for r in runs_of(c, task_id) if r["state"] == "skipped"])
        stop(c, task_id)
        assert len(skipped) == 1
        assert skipped[0]["started_at"] and skipped[0]["ended_at"] and "執行中" in skipped[0]["reason"]


def test_skip_429_keeps_once_task_and_runs_it_once_later(monkeypatch):
    with client() as c:
        task_id = make(c, schedule_kind="once", schedule_value="2099-01-01T00:00:00+08:00")
        monkeypatch.setattr(service, "MAX_ACTIVE", 0)
        make_due(task_id)
        assert until(lambda: [r for r in runs_of(c, task_id) if r["state"] == "skipped"])
        time.sleep(2.5)  # several more scheduler ticks while still blocked
        row = task_row(c, task_id)
        assert row["enabled"] and row["next_at"]
        assert [r["state"] for r in runs_of(c, task_id)] == ["skipped"]
        assert "上限" in runs_of(c, task_id)[0]["reason"]
        monkeypatch.undo()
        assert until(lambda: [r for r in runs_of(c, task_id) if r["state"] == "success"])
        time.sleep(1.5)
        assert sorted(r["state"] for r in runs_of(c, task_id)) == ["skipped", "success"]
        row = task_row(c, task_id)
        assert not row["enabled"] and row["next_at"] is None


@pytest.mark.parametrize("base", [BASE, "http://localhost:8000", "http://127.0.0.1:8765"])
def test_normal_web_operations(base):
    web = {"Content-Type": "application/json"}  # the page sends this on every request, with or without a body
    with client(base) as c:
        task_id = make(c)
        assert c.put(f"/api/tasks/{task_id}", json=task(name="renamed")).status_code == 200
        copy = c.post(f"/api/tasks/{task_id}/copy", headers=web)
        assert copy.status_code == 201
        assert c.delete("/api/tasks/" + copy.json()["id"], headers=web).status_code == 200
        run = c.post(f"/api/tasks/{task_id}/run", headers=web)
        assert run.status_code == 202
        assert until(lambda: c.get("/api/runs/" + run.json()["run_id"]).json()["state"] == "success")
        assert c.get("/api/runs/" + run.json()["run_id"] + "/stream").status_code == 200
        slow = make(c, "slow.py")
        rid = c.post(f"/api/tasks/{slow}/run", headers=web).json()["run_id"]
        assert c.post(f"/api/runs/{rid}/cancel", headers=web).status_code == 200
        stop(c, slow)
