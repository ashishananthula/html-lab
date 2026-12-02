"""Debug agent: diagnoses failed sandbox checks and proposes fixes."""

from collections.abc import Mapping
from typing import Any

from app.agents.base import BaseAgent, UNTRUSTED_INPUT_RULES
from app.agents.schemas import DebugResult


class DebugAgent(BaseAgent):
    def run(self, state: Mapping[str, Any]) -> dict[str, Any]:
        context = self.repository_context(state, 80_000)
        if context is None or not state.get("checks"):
            return self.pause("sandbox test/check output and repository context")
        result, usage = self.generate(
            f"{UNTRUSTED_INPUT_RULES} You are the Debug Agent. Diagnose the supplied failing checks and propose the smallest corrective file changes. Do not claim the fix was applied or re-tested.",
            {
                "task": state["description"],
                "repository_context": context,
                "current_changes": state.get("file_changes", []),
                "test_changes": state.get("test_changes", []),
                "checks": state["checks"],
                "debug_attempt": state.get("debug_attempts", 0) + 1,
            },
            DebugResult,
            state,
        )
        return {"debug_result": result, "debug_changes": result["file_changes"], "llm_usage": usage}
