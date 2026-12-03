from celery import Celery
import logging

from app.config import settings
from app.db import SessionLocal
from app.models import Task, WorkflowEvent

logger = logging.getLogger(__name__)

celery_app = Celery("forgeflow", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    task_track_started=True,
    task_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
)


@celery_app.task(name="forgeflow.diagnostics")
def collect_diagnostics() -> list[dict[str, str]]:
    from app.diagnostics import worker_checks

    return worker_checks()


@celery_app.task(name="forgeflow.process_task")
def process_task(task_id: str) -> None:
    try:
        from app.agents import AgentBudgetExceeded, AgentConfigurationError
        from app.workflow import agent_manager

        agent_manager.run(task_id)
    except Exception as error:
        if isinstance(error, AgentBudgetExceeded):
            status = "needs_help"
        elif isinstance(error, AgentConfigurationError):
            status = "awaiting_integrations"
        else:
            status = "failed"
        logger.exception("Workflow task %s ended with status %s", task_id, status)
        safe_error = (
            str(error)[:500]
            if status in {"needs_help", "awaiting_integrations"}
            else "Internal workflow error; see worker logs"
        )
        with SessionLocal() as session:
            task = session.get(Task, task_id)
            if task is not None:
                previous_stage = task.current_stage
                task.status = status
                task.current_stage = (
                    previous_stage
                    if status == "awaiting_integrations"
                    else "needs_help" if status == "needs_help" else "failed"
                )
                task.workflow_state = {
                    **(task.workflow_state or {}),
                    "error": safe_error if status in {"failed", "needs_help"} else None,
                    **({"help_reason": safe_error} if status == "needs_help" else {}),
                    **(
                        {
                            "pause_reason": safe_error,
                            "pending_integrations": ["LLM API configuration and model access"],
                        }
                        if status == "awaiting_integrations"
                        else {}
                    ),
                }
                event_payload = {"task_id": task.id, "status": status, "stage": task.current_stage}
                if status in {"needs_help", "awaiting_integrations"}:
                    event_payload["completed_stages"] = (task.workflow_state or {}).get("completed_stages", [])
                if status == "needs_help":
                    event_payload["help_reason"] = safe_error
                if status == "awaiting_integrations":
                    event_payload["pause_reason"] = safe_error
                    event_payload["pending_integrations"] = ["LLM API configuration and model access"]
                session.add(WorkflowEvent(task_id=task.id, event_type=status, stage=task.current_stage, status=status, payload=event_payload))
                session.commit()
