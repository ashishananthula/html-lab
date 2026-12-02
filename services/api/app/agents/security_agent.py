"""Security agent: reviews proposed changes for security risks."""

from collections.abc import Mapping
from typing import Any

from app.agents.base import BaseAgent, UNTRUSTED_INPUT_RULES
from app.agents.schemas import SecurityResult


class SecurityAgent(BaseAgent):
    def run(self, state: Mapping[str, Any]) -> dict[str, Any]:
        context = self.repository_context(state, 50_000)
        if context is None or not state.get("file_changes"):
            return self.pause("repository context and proposed code changes")
        result, usage = self.generate(
            f"{UNTRUSTED_INPUT_RULES} You are the Security Agent. Inspect the proposed changes for exploitable vulnerabilities, unsafe dependency or secret handling, and permission or data exposure risks. Report concrete findings; do not claim automated scanners ran.",
            {
                "task": state["description"],
                "repository_context": context,
                "code_changes": state["file_changes"],
                "test_changes": state.get("test_changes", []),
                "sandbox_checks": [
                    {"name": check.get("name"), "exit_code": check.get("exit_code")}
                    for check in state.get("checks", [])
                ],
            },
            SecurityResult,
            state,
        )
        return {"security_result": result, "llm_usage": usage, **result}
