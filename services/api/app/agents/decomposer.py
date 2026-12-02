"""Decomposer agent: assigns implementation subtasks and dependencies."""

from collections.abc import Mapping
from typing import Any

from app.agents.base import BaseAgent, UNTRUSTED_INPUT_RULES
from app.agents.schemas import DecomposerResult


class DecomposerAgent(BaseAgent):
    def run(self, state: Mapping[str, Any]) -> dict[str, Any]:
        result, usage = self.generate(
            f"{UNTRUSTED_INPUT_RULES} You are the Task Decomposer. Break the approved plan into small ordered subtasks and assign each to coding_agent, test_agent, review_agent, or security_agent. Return valid dependency IDs and do not assign work to planner or debug_agent.",
            {
                "task": state["description"],
                "plan": state.get("plan", []),
                "acceptance_criteria": state.get("acceptance_criteria", []),
            },
            DecomposerResult,
            state,
        )
        return {"decomposer_result": result, "llm_usage": usage, **result}
