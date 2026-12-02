"""Coding agent: proposes complete repository-relative file changes."""

from collections.abc import Mapping
from typing import Any

from app.agents.base import BaseAgent, UNTRUSTED_INPUT_RULES
from app.agents.schemas import CodingResult


class CodingAgent(BaseAgent):
    def run(self, state: Mapping[str, Any]) -> dict[str, Any]:
        context = self.repository_context(state, 80_000)
        if context is None:
            return self.pause("repository checkout and file context from the sandbox")
        result, usage = self.generate(
            f"{UNTRUSTED_INPUT_RULES} You are the Coding Agent. Implement the task using only the supplied repository files and plan. If prior changes, debug fixes, or failed checks are provided, incorporate them into a corrected complete change set. If human_feedback is present, it is the reviewing engineer's requested revision to the prior changes; apply it. Return complete file contents for minimal create/update/delete changes. Paths must be repository-relative. Do not claim changes were applied.",
            {
                "task": state["description"],
                "plan": state.get("plan", []),
                "subtasks": state.get("subtasks", []),
                "repository_context": context,
                "prior_changes": state.get("file_changes", []),
                "debug_changes": state.get("debug_changes", []),
                "test_changes": state.get("test_changes", []),
                "review_findings": state.get("findings", []),
                "human_feedback": state.get("human_feedback", ""),
                "failed_checks": state.get("checks", []) if state.get("debug_attempts", 0) else [],
            },
            CodingResult,
            state,
        )
        tests = {item["path"]: item for item in state.get("test_changes", [])}
        tests.update({item["path"]: item for item in result["file_changes"]})
        return {"coding_result": result, "file_changes": list(tests.values()), "llm_usage": usage}
