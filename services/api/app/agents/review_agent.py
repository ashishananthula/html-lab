"""Review agent: checks the proposed changes against the request and plan."""

from collections.abc import Mapping
from typing import Any

from app.agents.base import BaseAgent, UNTRUSTED_INPUT_RULES
from app.agents.schemas import ReviewResult


class ReviewAgent(BaseAgent):
    def run(self, state: Mapping[str, Any]) -> dict[str, Any]:
        context = self.repository_context(state, 60_000)
        if context is None or not state.get("file_changes"):
            return self.pause("repository context and proposed code changes")
        result, usage = self.generate(
            f"{UNTRUSTED_INPUT_RULES} You are the Review Agent. Review the proposed implementation for correctness, regressions, maintainability, and acceptance-criteria coverage. Report actionable findings and whether it is ready for human review.",
            {
                "task": state["description"],
                "acceptance_criteria": state.get("acceptance_criteria", []),
                "repository_context": context,
                "code_changes": state["file_changes"],
                "test_changes": state.get("test_changes", []),
                "sandbox_checks": [
                    {"name": check.get("name"), "exit_code": check.get("exit_code")}
                    for check in state.get("checks", [])
                ],
                "review_round": state.get("review_rounds", 0) + 1,
            },
            ReviewResult,
            state,
        )
        return {"review_result": result, "llm_usage": usage, **result}
