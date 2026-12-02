"""Adapters connecting the LangGraph role handlers to external services."""

import logging
from typing import Any

from app.github_service import GitHubIntegrationError, GitHubService
from app.sandbox_runner import SandboxRunner

logger = logging.getLogger(__name__)


def sandbox_checks(state: dict[str, Any]) -> dict[str, Any]:
    try:
        return SandboxRunner().run(state)
    except Exception:
        logger.exception("Sandbox execution failed before check results were returned")
        return {
            "workflow_status": "awaiting_integrations",
            "pending_integrations": ["sandbox runner"],
            "pause_reason": "Sandbox execution failed before check results were available",
        }


def draft_pull_request(state: dict[str, Any]) -> dict[str, Any]:
    try:
        result = GitHubService().create_draft_pr(
            repository=state["repository"],
            task_id=state["task_id"],
            description=state["description"],
            changes=state.get("file_changes", []),
            base_branch=state.get("base_branch", "main"),
            base_sha=state.get("base_commit_sha"),
            owner_id=state.get("owner_id"),
            base_is_empty=bool(state.get("repository_is_empty")),
        )
    except GitHubIntegrationError as error:
        if any(message in str(error) for message in ("do not differ", "closed pull request already exists", "branch already exists with different changes")):
            return {"workflow_status": "needs_help", "help_reason": str(error)}
        return {
            "workflow_status": "awaiting_integrations",
            "pending_integrations": ["GitHub write access for draft PR creation"],
            "pause_reason": str(error),
        }
    except Exception:
        logger.exception("GitHub draft pull request creation failed")
        return {
            "workflow_status": "awaiting_integrations",
            "pending_integrations": ["GitHub API connectivity and write access"],
            "pause_reason": "GitHub pull request creation failed; check connectivity and repository permissions",
        }
    return {**result, "workflow_status": "awaiting_human_review"}


def configured_integration_handlers() -> dict[str, Any]:
    return {"sandbox_checks": sandbox_checks, "draft_pull_request": draft_pull_request}
