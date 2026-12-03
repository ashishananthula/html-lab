import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _isolate  # noqa: E402,F401  (must precede app imports)

from app.db import Base, SessionLocal, engine  # noqa: E402
from app.diffing import build_change_review  # noqa: E402
from app.models import Task  # noqa: E402
from app.workflow import AgentManager  # noqa: E402


class DiffReviewTests(unittest.TestCase):
    def test_diff_counts_and_risks(self):
        review = build_change_review(
            [
                {"path": "app.py", "operation": "update", "content": "a\nB\nc\n"},
                {"path": ".github/workflows/ci.yml", "operation": "create", "content": "on: push\n"},
                {"path": "old.txt", "operation": "delete"},
            ],
            [{"path": "app.py", "content": "a\nb\nc\n"}, {"path": "old.txt", "content": "x\n"}],
            checks_passed=False,
            security_risk="medium",
        )
        app = review["files"][0]
        self.assertEqual((app["added"], app["removed"]), (1, 1))
        self.assertIn("-b", app["diff"])
        self.assertEqual(review["files_changed"], 3)
        text = " ".join(review["risks"])
        for expected in ("CI workflows", "deletes the file", "checks did not pass", "medium"):
            self.assertIn(expected, text)

    def test_update_without_original_is_noted(self):
        review = build_change_review([{"path": "x.py", "operation": "update", "content": "1\n"}], [], True, "low")
        self.assertTrue(review["files"][0]["notes"])
        self.assertEqual(review["risks"], [])


class GateTests(unittest.TestCase):
    def setUp(self):
        assert engine.dialect.name == "sqlite", "refusing to run against a real database"
        Base.metadata.create_all(bind=engine)
        self.prs = 0

        def pr(state):
            self.prs += 1
            return {"workflow_status": "awaiting_human_review", "pr_url": "https://github.com/a/b/pull/1"}

        ok = lambda extra=None: (lambda state: {**(extra or {})})  # noqa: E731
        self.handlers = {
            "planner": ok({"plan": ["p"]}), "decomposer": ok(), "test_agent": ok(),
            "coding_agent": ok({"file_changes": [{"path": "a.txt", "operation": "create", "content": "hi\n"}]}),
            "sandbox_checks": ok({"checks_passed": True, "checks": []}),
            "review_agent": ok({"approved": True}), "security_agent": ok({"risk_level": "low"}),
            "draft_pull_request": pr,
        }
        with SessionLocal() as s:
            t = Task(owner_id="1", repository="https://github.com/a/b", description="d", workflow_state={"require_pr_approval": True, "repository_context": {"files": []}, "base_branch": "main", "base_commit_sha": "x"})
            s.add(t)
            s.commit()
            self.task_id = t.id

    def _status(self):
        with SessionLocal() as s:
            t = s.get(Task, self.task_id)
            return t.status, t.current_stage, dict(t.workflow_state)

    def test_pauses_for_approval_then_creates_pr_once_approved(self):
        manager = AgentManager(self.handlers)
        manager.run(self.task_id)
        status, stage, state = self._status()
        self.assertEqual((status, stage), ("awaiting_pr_approval", "pr_approval"))
        self.assertEqual(self.prs, 0)
        self.assertEqual(state["change_review"]["files_changed"], 1)

        manager.run(self.task_id)  # still waiting: must not proceed
        self.assertEqual(self.prs, 0)

        with SessionLocal() as s:
            t = s.get(Task, self.task_id)
            t.workflow_state = {**t.workflow_state, "pr_approved": True}
            t.status, t.current_stage = "queued", "pr_approval"
            s.commit()
        manager.run(self.task_id)
        self.assertEqual(self.prs, 1)
        self.assertEqual(self._status()[0], "awaiting_human_review")

    def test_request_changes_reruns_coding_and_pauses_again(self):
        calls = []
        base = self.handlers["coding_agent"]
        self.handlers["coding_agent"] = lambda s: (calls.append(s.get("human_feedback")), base(s))[1]
        manager = AgentManager(self.handlers)
        manager.run(self.task_id)
        with SessionLocal() as s:
            t = s.get(Task, self.task_id)
            t.workflow_state = {**t.workflow_state, "human_feedback": "rename it", "pr_approved": False}
            t.status, t.current_stage = "queued", "human_changes"
            s.commit()
        manager.run(self.task_id)
        self.assertEqual(calls[-1], "rename it")
        self.assertEqual(self._status()[0], "awaiting_pr_approval")
        self.assertEqual(self.prs, 0)

    def test_opt_out_creates_pr_directly(self):
        with SessionLocal() as s:
            t = s.get(Task, self.task_id)
            t.workflow_state = {**t.workflow_state, "require_pr_approval": False}
            s.commit()
        AgentManager(self.handlers).run(self.task_id)
        self.assertEqual(self.prs, 1)


if __name__ == "__main__":
    unittest.main()
