"""Agent Manager and LangGraph workflow orchestration.

Agent implementations are injected by role. The graph owns ordering, checkpoint
state, gating, and retries; it does not pretend an unconfigured agent ran.
"""

import json
import logging
from collections.abc import Callable, Mapping
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.db import SessionLocal
from app.diffing import build_change_review
from app.agents import (
    AgentBudgetExceeded,
    AgentConfigurationError,
    AgentOutputError,
    AgentProviderError,
    build_agent_handlers,
)
from app.github_service import GitHubIntegrationError, GitHubService
from app.integrations import configured_integration_handlers
from app.models import Task

logger = logging.getLogger(__name__)

AgentState = TypedDict(
    "AgentState",
    {
        "task_id": str,
        "owner_id": str,
        "repository": str,
        "description": str,
        "status": str,
        "current_stage": str,
        "completed_stages": list[str],
        "pending_integrations": list[str],
        "agent_outputs": dict[str, Any],
        "agent_runs": list[dict[str, Any]],
        "checks": list[dict[str, Any]],
        "checks_passed": bool | None,
        "debug_attempts": int,
        "error": str | None,
        "planner_result": dict[str, Any],
        "goal": str,
        "plan": list[str],
        "acceptance_criteria": list[str],
        "risks": list[str],
        "decomposer_result": dict[str, Any],
        "subtasks": list[dict[str, Any]],
        "repository_context": dict[str, Any],
        "coding_result": dict[str, Any],
        "file_changes": list[dict[str, Any]],
        "test_result": dict[str, Any],
        "test_plan": list[str],
        "test_changes": list[dict[str, Any]],
        "review_result": dict[str, Any],
        "approved": bool,
        "findings": list[dict[str, Any]],
        "security_result": dict[str, Any],
        "risk_level": str,
        "debug_result": dict[str, Any],
        "debug_changes": list[dict[str, Any]],
        "pause_reason": str | None,
        "require_plan_approval": bool,
        "plan_approved": bool,
        "require_pr_approval": bool,
        "pr_approved": bool,
        "change_review": dict[str, Any],
        "human_feedback": str,
        "review_rounds": int,
        "max_review_rounds": int,
        "help_reason": str | None,
        "stalled": bool,
        "base_branch": str,
        "base_commit_sha": str,
        "repository_is_empty": bool,
        "repository_error": str,
    },
    total=False,
)

AgentHandler = Callable[[AgentState], Mapping[str, Any]]
MAX_DEBUG_ATTEMPTS = 3
MAX_REVIEW_ROUNDS = 3

AGENT_ROLES = (
    "planner",
    "decomposer",
    "test_agent",
    "coding_agent",
    "sandbox_checks",
    "debug_agent",
    "review_agent",
    "security_agent",
    "draft_pull_request",
)

_NEXT_STAGE = {
    "planner": "decomposer",
    "decomposer": "test_agent",
    "test_agent": "coding_agent",
    "coding_agent": "sandbox_checks",
    "debug_agent": "coding_agent",
    "review_agent": "security_agent",
    "security_agent": "draft_pull_request",
}


class AgentManager:
    """Runs and persists the repository task workflow through LangGraph.

    Handlers receive the current workflow state and return JSON-serializable
    state updates. Supply handlers by role as model and sandbox integrations are
    implemented. Missing handlers put the task into ``awaiting_integrations``.
    """

    def __init__(self, handlers: Mapping[str, AgentHandler] | None = None):
        self.handlers = dict(build_agent_handlers() if handlers is None else handlers)
        if handlers is None:
            self.handlers.update(configured_integration_handlers())
        unknown_roles = set(self.handlers) - set(AGENT_ROLES)
        if unknown_roles:
            raise ValueError(f"Unknown agent handler roles: {', '.join(sorted(unknown_roles))}")
        self.graph = self._build_graph()

    def run(self, task_id: str) -> AgentState | None:
        """Load a task, run from its persisted checkpoint, and return final state."""
        with SessionLocal() as session:
            task = session.get(Task, task_id)
            if task is None:
                return None
            if task.status in {
                "completed",
                "failed",
                "checks_failed",
                "awaiting_human_review",
                "queue_failed",
                "changes_requested",
                "security_blocked",
                "needs_help",
                "awaiting_plan_approval",
                "awaiting_pr_approval",
            }:
                return None
            saved = dict(task.workflow_state or {})
            state: AgentState = {
                **saved,
                "task_id": task.id,
                "owner_id": task.owner_id or "",
                "repository": task.repository,
                "description": task.description,
                "status": task.status,
                "current_stage": task.current_stage,
                "completed_stages": saved.get("completed_stages", []),
                "pending_integrations": saved.get("pending_integrations", []),
                "agent_outputs": saved.get("agent_outputs", {}),
                "agent_runs": saved.get("agent_runs", []),
                "checks": saved.get("checks", []),
                "checks_passed": saved.get("checks_passed"),
                "debug_attempts": saved.get("debug_attempts", 0),
                "error": saved.get("error"),
                "require_plan_approval": saved.get("require_plan_approval", False),
                "plan_approved": saved.get("plan_approved", False),
                "pr_approved": saved.get("pr_approved", False),
                "review_rounds": saved.get("review_rounds", 0),
                "max_review_rounds": saved.get("max_review_rounds", MAX_REVIEW_ROUNDS),
                "base_branch": saved.get("base_branch", "main"),
                "base_commit_sha": saved.get("base_commit_sha", ""),
                "repository_is_empty": saved.get("repository_is_empty", False),
            }

        if not state.get("repository_context"):
            try:
                snapshot = GitHubService().fetch_snapshot(state["repository"], state.get("owner_id"))
                state["repository_context"] = {"files": snapshot["files"], "source": snapshot["source"], "is_empty": snapshot.get("is_empty", False)}
                state["base_branch"] = snapshot["default_branch"]
                state["base_commit_sha"] = snapshot["base_sha"]
                state["repository_is_empty"] = snapshot.get("is_empty", False)
                state.pop("repository_error", None)
                state.pop("pause_reason", None)
                if state.get("current_stage") == "repository_checkout":
                    state["status"] = "queued"
                    state["current_stage"] = "queued"
                    state["pending_integrations"] = []
                # Save the repository snapshot before the first LLM request so
                # credential errors can be fixed and retried without redownloading it.
                self._persist(task_id, "queued", state)
            except GitHubIntegrationError as error:
                state["repository_error"] = str(error)[:500]
                state["status"] = "awaiting_integrations"
                state["current_stage"] = "repository_checkout"
                state["pending_integrations"] = ["GitHub repository checkout"]
                state["pause_reason"] = f"Repository checkout failed: {str(error)[:400]}"
                self._persist(task_id, "repository_checkout", state)
                return state

        if state["status"] == "awaiting_integrations":
            pending_stage = state["current_stage"]
            if pending_stage not in self.handlers:
                return state

        return self.graph.invoke(state)

    def _run_agent(self, role: str) -> Callable[[AgentState], dict[str, Any]]:
        def node(state: AgentState) -> dict[str, Any]:
            outputs = dict(state.get("agent_outputs", {}))
            runs = list(state.get("agent_runs", []))
            completed = list(state.get("completed_stages", []))
            pending = list(state.get("pending_integrations", []))
            handler = self.handlers.get(role)

            if handler is None:
                output: dict[str, Any] = {"status": "not_configured"}
                if role not in pending:
                    pending.append(role)
                workflow_status = "awaiting_integrations"
                if role in {"planner", "decomposer", "test_agent", "coding_agent", "debug_agent", "review_agent", "security_agent"}:
                    pause_reason = (
                        "Configure LLM_API_KEY, LLM_MODEL, and positive input/output token prices in .env, "
                        "then rebuild/restart the worker before resuming this task."
                    )
                else:
                    pause_reason = f"Workflow handler '{role}' is not configured."
                updates: dict[str, Any] = {"pause_reason": pause_reason}
            else:
                try:
                    updates = dict(handler(state))
                    workflow_status = str(updates.pop("workflow_status", "running"))
                except AgentBudgetExceeded:
                    updates = {
                        "pause_reason": "The configured LLM task budget was reached. Increase the task limits and resume this stage."
                    }
                    workflow_status = "awaiting_integrations"
                except AgentConfigurationError:
                    updates = {
                        "pause_reason": "The LLM provider rejected the configured credentials or model. Fix the worker configuration and resume this stage."
                    }
                    workflow_status = "awaiting_integrations"
                except AgentProviderError as error:
                    logger.warning("Agent %s could not use the LLM provider for task %s: %s", role, state["task_id"], error)
                    updates = {"pause_reason": str(error)}
                    workflow_status = "awaiting_integrations"
                except AgentOutputError:
                    logger.exception("Agent %s returned an unusable response for task %s", role, state["task_id"])
                    updates = {
                        "pause_reason": "The LLM replied, but not in the expected format. Resume this stage to retry; if it keeps happening, try another model."
                    }
                    workflow_status = "awaiting_integrations"
                requested_pending = updates.pop("pending_integrations", [])
                if workflow_status == "awaiting_integrations" and not requested_pending:
                    requested_pending = [role]
                if role == "sandbox_checks" and type(updates.get("checks_passed")) is not bool:
                    workflow_status = "awaiting_integrations"
                    requested_pending = [*requested_pending, "sandbox check results"]
                    updates.setdefault("pause_reason", "Sandbox handler did not return a check result")
                for integration in requested_pending:
                    if integration not in pending:
                        pending.append(integration)
                is_blocked = workflow_status == "awaiting_integrations"
                output_status = "blocked" if is_blocked else "completed"
                output = {**updates, "status": output_status}
                if is_blocked:
                    pending = list(dict.fromkeys([*pending, role]))
                else:
                    pending = []
                    completed.append(role)
                    updates.setdefault("pause_reason", None)

                if role == "decomposer" and workflow_status == "running" and state.get("require_plan_approval") and not state.get("plan_approved"):
                    workflow_status = "awaiting_plan_approval"

            outputs[role] = output
            run_record = {
                "role": role,
                "attempt": state.get("debug_attempts", 0) + (1 if role == "debug_agent" else 0),
                "status": output["status"],
                "output": output,
            }
            runs.append(run_record)

            next_state = {
                **updates,
                "status": workflow_status,
                "current_stage": role,
                "completed_stages": completed,
                "pending_integrations": pending,
                "agent_outputs": outputs,
                "agent_runs": runs,
                "debug_attempts": state.get("debug_attempts", 0)
                + (1 if role == "debug_agent" and handler is not None else 0),
                "review_rounds": state.get("review_rounds", 0)
                + (1 if role == "review_agent" and handler is not None else 0),
            }
            if role == "sandbox_checks":
                next_state.setdefault("checks_passed", None)
                next_state.setdefault("checks", [])
            self._persist(state["task_id"], role, {**state, **next_state})
            return next_state

        return node

    def _persist(self, task_id: str, stage: str, state: AgentState) -> None:
        from app.models import WorkflowEvent

        snapshot = {
            key: value
            for key, value in state.items()
            if key not in {"task_id", "repository", "description", "current_stage"}
        }
        try:
            json.dumps(snapshot)
        except (TypeError, ValueError) as error:
            raise ValueError("Agent handler state updates must be JSON serializable") from error

        with SessionLocal() as session:
            task = session.get(Task, task_id)
            if task is None:
                raise LookupError(f"Task {task_id} disappeared during workflow execution")
            task.current_stage = stage
            task.status = state.get("status", "running")
            task.workflow_state = snapshot
            safe_keys = {
                "completed_stages", "pending_integrations", "plan", "acceptance_criteria",
                "require_plan_approval", "plan_approved", "checks_passed", "debug_attempts",
                "review_rounds", "help_reason", "pause_reason", "error", "queue_error", "pr_url",
                "branch", "commit_sha", "file_changes", "llm_usage",
                "repository_error", "checks", "findings", "risk_level",
                "test_plan", "review_result", "security_result", "subtasks",
                "change_review", "require_pr_approval", "pr_approved",
            }
            session.add(WorkflowEvent(
                task_id=task_id,
                event_type="stage_progress",
                stage=stage,
                status=task.status,
                payload={key: value for key, value in snapshot.items() if key in safe_keys},
            ))
            session.commit()

    def _start_route(self, state: AgentState) -> str:
        status = state.get("status", "queued")
        if status in {
            "completed",
            "failed",
            "checks_failed",
            "awaiting_human_review",
            "queue_failed",
            "changes_requested",
            "security_blocked",
            "needs_help",
            "awaiting_plan_approval",
            "awaiting_pr_approval",
        }:
            return "stop"

        stage = state.get("current_stage", "queued")
        if status == "awaiting_integrations" and stage not in self.handlers:
            return "stop"
        if stage == "queued":
            return "planner"
        if stage == "plan_approval" and state.get("plan_approved"):
            return "test_agent"
        if stage == "pr_approval" and state.get("pr_approved"):
            return "draft_pull_request"
        if stage == "human_changes":
            return "coding_agent"
        if stage == "decomposer" and status == "awaiting_plan_approval":
            return "stop"
        if stage in state.get("completed_stages", []):
            if stage == "sandbox_checks":
                return self._check_route(state)
            if stage == "review_agent":
                return self._review_route(state)
            if stage == "security_agent":
                return self._security_route(state)
            return _NEXT_STAGE.get(stage, "stop")
        if stage in AGENT_ROLES:
            return stage
        return "planner"

    def _after_agent(self, role: str, next_stage: str) -> Callable[[AgentState], str]:
        def route(state: AgentState) -> str:
            if state.get("agent_outputs", {}).get(role, {}).get("status") != "completed":
                return "stop"
            if role == "decomposer" and state.get("status") == "awaiting_plan_approval":
                return "awaiting_plan_approval"
            return next_stage

        return route

    def _check_route(self, state: AgentState) -> str:
        if state.get("agent_outputs", {}).get("sandbox_checks", {}).get("status") != "completed":
            return "stop"
        if state.get("checks_passed") is True:
            return "review_agent"
        if state.get("checks_passed") is False:
            if state.get("debug_attempts", 0) >= MAX_DEBUG_ATTEMPTS or (state.get("stalled") and state.get("debug_attempts", 0) > 0):
                return "needs_help"
            return "debug_agent"
        return "stop"

    def _after_debug(self, state: AgentState) -> str:
        if state.get("agent_outputs", {}).get("debug_agent", {}).get("status") != "completed":
            return "stop"
        return "coding_agent"

    def _review_route(self, state: AgentState) -> str:
        if state.get("agent_outputs", {}).get("review_agent", {}).get("approved") is False:
            if state.get("review_rounds", 0) >= state.get("max_review_rounds", MAX_REVIEW_ROUNDS):
                return "needs_help"
            return "coding_agent"
        return "security_agent"

    def _security_route(self, state: AgentState) -> str:
        risk_level = state.get("agent_outputs", {}).get("security_agent", {}).get("risk_level")
        if risk_level in {"critical", "high"}:
            return "security_blocked"
        if state.get("require_pr_approval") and not state.get("pr_approved"):
            return "pr_approval"
        return "draft_pull_request"

    def _await_pr_approval(self, state: AgentState) -> dict[str, Any]:
        context = state.get("repository_context") or {}
        review = build_change_review(
            state.get("file_changes", []),
            context.get("files") if isinstance(context, dict) else None,
            state.get("checks_passed"),
            state.get("agent_outputs", {}).get("security_agent", {}).get("risk_level"),
        )
        updates = {"status": "awaiting_pr_approval", "current_stage": "pr_approval", "change_review": review}
        self._persist(state["task_id"], "pr_approval", {**state, **updates})
        return updates

    def _mark_terminal(self, status: str, stage: str) -> Callable[[AgentState], dict[str, Any]]:
        def node(state: AgentState) -> dict[str, Any]:
            self._persist(state["task_id"], stage, {**state, "status": status})
            return {"status": status, "current_stage": stage}

        return node

    def _needs_help(self, state: AgentState) -> dict[str, Any]:
        if state.get("stalled"):
            reason = "Sandbox checks timed out; inspect the check output and rerun the task"
        elif state.get("checks_passed") is False:
            reason = f"Sandbox checks still fail after {state.get('debug_attempts', 0)} debug attempts"
        else:
            reason = f"Review requested changes after {state.get('review_rounds', 0)} revision rounds"
        next_state = {**state, "status": "needs_help", "current_stage": "needs_help", "help_reason": reason}
        logger.warning("Task %s needs human help: %s", state["task_id"], reason)
        self._persist(state["task_id"], "needs_help", next_state)
        return {"status": "needs_help", "current_stage": "needs_help", "help_reason": reason}

    def _security_blocked(self, state: AgentState) -> dict[str, Any]:
        reason = "Security review found high or critical risk; inspect findings before continuing"
        next_state = {**state, "status": "security_blocked", "current_stage": "security_blocked", "help_reason": reason}
        logger.warning("Task %s blocked by security review", state["task_id"])
        self._persist(state["task_id"], "security_blocked", next_state)
        return {"status": "security_blocked", "current_stage": "security_blocked", "help_reason": reason}

    def _build_graph(self):
        graph = StateGraph(AgentState)
        for role in AGENT_ROLES:
            graph.add_node(role, self._run_agent(role))
        graph.add_node("needs_help", self._needs_help)
        graph.add_node("security_blocked", self._security_blocked)
        graph.add_node("pr_approval", self._await_pr_approval)

        stage_edges = {
            "planner": "decomposer",
            "decomposer": "test_agent",
            "test_agent": "coding_agent",
            "coding_agent": "sandbox_checks",
        }
        graph.add_conditional_edges(
            START,
            self._start_route,
            {
                **{role: role for role in AGENT_ROLES},
                "needs_help": "needs_help",
                "security_blocked": "security_blocked",
                "pr_approval": "pr_approval",
                "stop": END,
            },
        )

        for role, next_stage in stage_edges.items():
            destinations = {next_stage: next_stage, "stop": END}
            if role == "decomposer":
                destinations["awaiting_plan_approval"] = END
            graph.add_conditional_edges(
                role,
                self._after_agent(role, next_stage),
                destinations,
            )

        graph.add_conditional_edges(
            "sandbox_checks",
            self._check_route,
            {
                "review_agent": "review_agent",
                "debug_agent": "debug_agent",
                "needs_help": "needs_help",
                "stop": END,
            },
        )
        graph.add_conditional_edges(
            "debug_agent",
            self._after_debug,
            {"coding_agent": "coding_agent", "stop": END},
        )
        graph.add_conditional_edges(
            "review_agent",
            lambda state: (
                self._review_route(state)
                if state.get("agent_outputs", {}).get("review_agent", {}).get("status") == "completed"
                else "stop"
            ),
            {
                "security_agent": "security_agent",
                "coding_agent": "coding_agent",
                "needs_help": "needs_help",
                "stop": END,
            },
        )
        graph.add_conditional_edges(
            "security_agent",
            lambda state: (
                self._security_route(state)
                if state.get("agent_outputs", {}).get("security_agent", {}).get("status") == "completed"
                else "stop"
            ),
            {"draft_pull_request": "draft_pull_request", "pr_approval": "pr_approval", "security_blocked": "security_blocked", "stop": END},
        )
        graph.add_edge("draft_pull_request", END)
        graph.add_edge("pr_approval", END)
        graph.add_edge("needs_help", END)
        graph.add_edge("security_blocked", END)
        return graph.compile()


agent_manager = AgentManager()


def run_workflow(task_id: str, repository: str, description: str) -> AgentState | None:
    """Compatibility entry point; task context is loaded by the manager from PostgreSQL."""
    del repository, description
    return agent_manager.run(task_id)
