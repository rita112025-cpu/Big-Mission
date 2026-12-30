import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ["MISSION_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(ROOT / "backend"))
import app as service

BASE = "http://127.0.0.1:8000"


def client():
    return TestClient(service.app, base_url=BASE, headers={"Origin": BASE})


def task(**extra):
    data = dict(name="toggle-test", kind="python", target=str(ROOT / "examples" / "success.py"),
                cwd=str(ROOT), args=[], env={"FOO": "bar", "X-Test": "header"},
                timeout=5, retries=0, enabled=True, schedule_kind="interval", schedule_value="3600")
    data.update(extra)
    return data


def stored(task_id):
    with service.conn() as db:
        return dict(db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())


def test_toggle_enabled_preserves_env_and_schedule():
    with client() as c:
        created = c.post("/api/tasks", json=task())
        assert created.status_code == 201, created.text
        before = created.json()
        task_id = before["id"]
        env_before = json.loads(stored(task_id)["env"])
        assert env_before == {"FOO": "bar", "X-Test": "header"}

        disabled = c.patch("/api/tasks/" + task_id + "/enabled", json={"enabled": False})
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["next_at"] == before["next_at"]

        r = c.patch("/api/tasks/" + task_id + "/enabled", json={"enabled": True})
        assert r.status_code == 200, r.text
        after = r.json()
        assert after["enabled"] is True
        assert datetime.fromisoformat(after["next_at"]) > datetime.fromisoformat(before["next_at"])
        assert json.loads(stored(task_id)["env"]) == env_before
        assert after["name"] == before["name"]
        assert after["args"] == before["args"]


def test_toggle_unknown_task_is_404():
    with client() as c:
        assert c.patch("/api/tasks/no-such-task/enabled", json={"enabled": False}).status_code == 404


def test_toggle_without_origin_is_forbidden():
    with TestClient(service.app, base_url=BASE) as c:
        r = c.patch("/api/tasks/no-such-task/enabled", json={"enabled": False})
        assert r.status_code == 403


def test_reenabling_expired_once_task_does_not_run_or_error(monkeypatch):
    anchor = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "now", lambda: anchor)
    expired = service.iso(anchor - timedelta(minutes=5))

    with client() as c:
        created = c.post("/api/tasks", json=task(
            enabled=False, schedule_kind="once", schedule_value=expired))
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]
        with service.conn() as db:
            db.execute("UPDATE tasks SET next_at=? WHERE id=?", (expired, task_id))

        r = c.patch(f"/api/tasks/{task_id}/enabled", json={"enabled": True})
        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is True
        assert r.json()["next_at"] is None
        time.sleep(1.2)
        assert not [run for run in c.get("/api/runs").json() if run["task_id"] == task_id]


def test_reenabling_interval_and_cron_recalculates_next_at(monkeypatch):
    anchor = datetime(2030, 1, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "now", lambda: anchor)

    with client() as c:
        for schedule_kind, schedule_value in (("interval", "3600"), ("cron", "*/5 * * * *")):
            created = c.post("/api/tasks", json=task(
                enabled=False, schedule_kind=schedule_kind, schedule_value=schedule_value))
            assert created.status_code == 201, created.text
            task_id = created.json()["id"]

            with service.conn() as db:
                db.execute("UPDATE tasks SET next_at=? WHERE id=?",
                           (service.iso(anchor - timedelta(minutes=10)), task_id))

            r = c.patch(f"/api/tasks/{task_id}/enabled", json={"enabled": True})
            assert r.status_code == 200, r.text
            expected = service.calculate_next(schedule_kind, schedule_value, anchor)
            assert r.json()["next_at"] == service.iso(expected)
            assert expected > anchor
