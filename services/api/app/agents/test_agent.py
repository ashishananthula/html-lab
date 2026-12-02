"""Test agent: derives test plans and proposed test-file changes."""

from collections.abc import Mapping
from typing import Any

from app.agents.base import BaseAgent, UNTRUSTED_INPUT_RULES
from app.agents.schemas import TestResult


class TestAgent(BaseAgent):
    def run(self, state: Mapping[str, Any]) -> dict[str, Any]:
        context = self.repository_context(state, 40_000)
        if context is None:
            return self.pause("repository checkout and file context from the sandbox")
        result, usage = self.generate(
            f"{UNTRUSTED_INPUT_RULES} You are the Test Agent. Before implementation, derive meaningful tests from the plan and acceptance criteria. Create or update tests from the specification and repository conventions. Return test file changes as complete file contents; do not claim tests were executed.",
            {
                "task": state["description"],
                "plan": state.get("plan", []),
                "acceptance_criteria": state.get("acceptance_criteria", []),
                "repository_context": context,
            },
            TestResult,
            state,
        )
        return {"test_result": result, "test_changes": result["test_changes"], "llm_usage": usage}
