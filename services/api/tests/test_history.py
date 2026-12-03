import hashlib
import hmac
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["API_AUTH_TOKEN"] = "secret-token"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _isolate  # noqa: E402,F401  (must precede app imports)

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.config import settings  # noqa: E402
from pydantic import SecretStr  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.models import Task  # noqa: E402


def headers(user: str):
    sig = hmac.new(b"secret-token", user.encode(), hashlib.sha256).hexdigest()
    return {"Authorization": "Bearer secret-token", "X-ForgeFlow-User-ID": user, "X-ForgeFlow-User-Signature": sig}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self._token = settings.api_auth_token
        settings.api_auth_token = SecretStr("secret-token")
        self.addCleanup(setattr, settings, "api_auth_token", self._token)
        assert engine.dialect.name == "sqlite", "refusing to run against a real database"
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        now = datetime.now(timezone.utc)
        with SessionLocal() as s:
            s.add_all([
                Task(id="t-old", owner_id="1", repository="https://github.com/a/b", description="old", status="completed", current_stage="draft_pull_request", created_at=now - timedelta(hours=2),
                     workflow_state={"pr_url": "https://github.com/a/b/pull/3", "checks_passed": True, "repository_context": {"files": ["huge"]}}),
                Task(id="t-new", owner_id="1", repository="https://github.com/a/b", description="x" * 500, status="failed", current_stage="failed", created_at=now,
                     workflow_state={"completed_stages": ["planner", "decomposer"]}),
                Task(id="t-other", owner_id="2", repository="https://github.com/c/d", description="not mine", status="queued", current_stage="queued"),
            ])
            s.commit()
        self.client = TestClient(main.app)

    def test_lists_only_own_tasks_newest_first_with_summary(self):
        data = self.client.get("/tasks", headers=headers("1")).json()
        self.assertEqual([t["id"] for t in data], ["t-new", "t-old"])
        self.assertEqual(len(data[0]["description"]), 200)
        self.assertEqual(data[1]["pr_url"], "https://github.com/a/b/pull/3")
        self.assertIs(data[1]["checks_passed"], True)
        self.assertNotIn("workflow_state", data[0])

    def test_requires_signed_user(self):
        self.assertEqual(self.client.get("/tasks", headers={"Authorization": "Bearer secret-token"}).status_code, 401)

    def test_resume_failed_task_continues_after_last_completed_stage(self):
        with mock.patch.object(main.process_task, "apply_async") as enqueue:
            r = self.client.post("/tasks/t-new/resume", headers=headers("1"))
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(r.json()["current_stage"], "decomposer")
        self.assertEqual(r.json()["status"], "queued")
        enqueue.assert_called_once()

    def test_cannot_resume_completed_or_foreign_task(self):
        with mock.patch.object(main.process_task, "apply_async"):
            self.assertEqual(self.client.post("/tasks/t-old/resume", headers=headers("1")).status_code, 409)
            self.assertEqual(self.client.post("/tasks/t-new/resume", headers=headers("2")).status_code, 404)


if __name__ == "__main__":
    unittest.main()
