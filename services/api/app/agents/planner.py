"""Planner agent: turns the user request into a goal and acceptance plan."""

from collections.abc import Mapping
from typing import Any

from app.agents.base import BaseAgent, UNTRUSTED_INPUT_RULES
from app.agents.schemas import PlannerResult


class PlannerAgent(BaseAgent):
    def run(self, state: Mapping[str, Any]) -> dict[str, Any]:
        result, usage = self.generate(
            f"{UNTRUSTED_INPUT_RULES} You are the AI Planner for a software engineering task. Produce a clear goal, ordered plan, testable acceptance criteria, and risks. Do not propose changes outside the user's request.",
            {"repository": state["repository"], "task": state["description"]},
            PlannerResult,
            state,
        )
        return {"planner_result": result, "llm_usage": usage, **result}
