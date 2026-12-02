"""Construct model-backed role handlers from the application configuration."""

from typing import Any

from app.agents.coding_agent import CodingAgent
from app.agents.debug_agent import DebugAgent
from app.agents.decomposer import DecomposerAgent
from app.agents.llm_client import OpenAICompatibleClient
from app.agents.planner import PlannerAgent
from app.agents.review_agent import ReviewAgent
from app.agents.security_agent import SecurityAgent
from app.agents.test_agent import TestAgent
from app.config import settings


def build_agent_handlers() -> dict[str, Any]:
    if not settings.llm_is_configured:
        return {}
    client = OpenAICompatibleClient(
        settings.llm_api_base_url,
        settings.llm_api_key.get_secret_value(),
        settings.llm_model,
    )
    return {
        "planner": PlannerAgent(client).run,
        "decomposer": DecomposerAgent(client).run,
        "coding_agent": CodingAgent(client).run,
        "test_agent": TestAgent(client).run,
        "debug_agent": DebugAgent(client).run,
        "review_agent": ReviewAgent(client).run,
        "security_agent": SecurityAgent(client).run,
    }
