from contextlib import asynccontextmanager
import hmac
import hashlib
import asyncio
import json
import logging
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from redis import Redis
from sqlalchemy import delete, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.diagnostics import run_diagnostics, worker_unavailable
from app.db import Base, SessionLocal, engine
from app.models import ForgeUser, Task, UserRepositoryAccess, WorkflowEvent
from app.schemas import ChangeRequest, GitHubUserSync, TaskCreate, TaskRead, TaskSummary, normalize_github_repository
from app.worker import collect_diagnostics, process_task

logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.app_env.lower() == "production" and not settings.api_auth_token.get_secret_value().strip():
        raise RuntimeError("API_AUTH_TOKEN is required when APP_ENV=production")
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS owner_id VARCHAR(32)"))
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_owner_id ON tasks (owner_id)"))
    yield


app = FastAPI(title="ForgeFlow API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization", "Last-Event-ID"],
)


def get_db():
    with SessionLocal() as session:
        yield session


def require_api_auth(credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)):
    expected = settings.api_auth_token.get_secret_value().strip()
    if not expected:
        if settings.app_env.lower() == "production":
            raise HTTPException(status_code=503, detail="API authentication is not configured")
        return
    token = credentials.credentials if credentials and credentials.scheme.lower() == "bearer" else ""
    if not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing API token", headers={"WWW-Authenticate": "Bearer"})


def require_user_id(
    user_id: str | None = Header(default=None, alias="X-ForgeFlow-User-ID"),
    signature: str | None = Header(default=None, alias="X-ForgeFlow-User-Signature"),
) -> str:
    # The web gateway also presents API_AUTH_TOKEN as bearer authorization.
    # Use that already-shared service credential for the signed user identity;
    # WEB_SESSION_SECRET remains private to browser cookie signing in the web app.
    secret = settings.api_auth_token.get_secret_value().strip()
    if not secret:
        raise HTTPException(status_code=503, detail="API_AUTH_TOKEN must be configured for user authentication")
    expected = hmac.new(secret.encode(), (user_id or "").encode(), hashlib.sha256).hexdigest()
    if not user_id or not signature or not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=401, detail="A valid signed GitHub user session is required")
    return user_id


def _repository_key(repository: str) -> str:
    normalized = normalize_github_repository(repository)
    return normalized.removeprefix("https://github.com/").lower()


def _owned_task(db: Session, task_id: str, user_id: str, for_update: bool = False) -> Task:
    query = select(Task).where(Task.id == task_id)
    if for_update:
        query = query.with_for_update()
    task = db.scalar(query)
    if task is None or task.owner_id != user_id:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


def _event_payload(task: Task) -> dict:
    state = task.workflow_state or {}
    keys = (
        "completed_stages", "pending_integrations", "plan", "acceptance_criteria",
        "require_plan_approval", "plan_approved", "checks_passed", "debug_attempts",
        "review_rounds", "help_reason", "pause_reason", "error", "queue_error", "pr_url",
        "branch", "commit_sha", "file_changes", "llm_usage",
        "repository_error", "checks", "findings", "risk_level",
        "test_plan", "review_result", "security_result", "subtasks",
        "change_review", "require_pr_approval", "pr_approved",
    )
    return {"task_id": task.id, "status": task.status, "stage": task.current_stage,
            **{key: state[key] for key in keys if key in state}}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def readiness():
    queue = Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        queue.ping()
    except Exception as error:
        logger.warning("Readiness check failed: %s", error)
        raise HTTPException(status_code=503, detail="Database or work queue is unavailable") from error
    finally:
        queue.close()
    return {"status": "ready", "database": "ok", "queue": "ok"}


@app.get("/diagnostics", dependencies=[Depends(require_api_auth)])
def diagnostics(user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    rows = db.execute(
        select(UserRepositoryAccess.repository, UserRepositoryAccess.can_write).where(UserRepositoryAccess.user_id == user_id)
    ).all()
    try:
        from_worker = collect_diagnostics.apply_async(expires=30).get(timeout=30)
    except Exception as error:
        logger.warning("Worker diagnostics failed: %s", type(error).__name__)
        from_worker = worker_unavailable()
    return run_diagnostics([(row[0], bool(row[1])) for row in rows], from_worker)


@app.post("/github/connections/sync", dependencies=[Depends(require_api_auth)])
def sync_github_connection(payload: GitHubUserSync, db: Session = Depends(get_db)):
    if not settings.api_auth_token.get_secret_value().strip():
        raise HTTPException(status_code=503, detail="Set API_AUTH_TOKEN before enabling GitHub account sign-in")
    user = db.get(ForgeUser, payload.github_user_id)
    if user is None:
        user = ForgeUser(github_user_id=payload.github_user_id, github_login=payload.github_login)
        db.add(user)
    else:
        user.github_login = payload.github_login
    db.flush()
    db.execute(delete(UserRepositoryAccess).where(UserRepositoryAccess.user_id == payload.github_user_id))
    seen: set[str] = set()
    for item in payload.repositories:
        key = _repository_key(item.repository)
        if key in seen:
            continue
        seen.add(key)
        db.add(UserRepositoryAccess(
            user_id=payload.github_user_id,
            repository=key,
            installation_id=item.installation_id,
            can_write=item.can_write,
        ))
    db.commit()
    return {"github_user_id": payload.github_user_id, "github_login": payload.github_login, "repositories": len(seen)}


@app.get("/github/repositories", dependencies=[Depends(require_api_auth)])
def list_github_repositories(user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    records = db.scalars(
        select(UserRepositoryAccess).where(UserRepositoryAccess.user_id == user_id).order_by(UserRepositoryAccess.repository)
    ).all()
    return [{"repository": item.repository, "can_write": item.can_write} for item in records]


@app.post("/tasks", response_model=TaskRead, status_code=202, dependencies=[Depends(require_api_auth)])
def create_task(payload: TaskCreate, user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    repository_access = db.get(UserRepositoryAccess, (user_id, _repository_key(payload.repository)))
    if repository_access is None:
        raise HTTPException(status_code=403, detail="Connect the GitHub App and grant access to this repository first")
    if not repository_access.can_write:
        raise HTTPException(status_code=403, detail="Your GitHub account needs write access to create a draft pull request")
    task = Task(
        owner_id=user_id,
        repository=payload.repository,
        description=payload.description,
        status="queued",
        current_stage="queued",
        workflow_state={
            "completed_stages": [],
            "plan": [],
            "pending_integrations": [],
            "debug_attempts": 0,
            "require_plan_approval": payload.require_plan_approval,
            "plan_approved": False,
            "require_pr_approval": payload.require_pr_approval,
            "pr_approved": False,
            "review_rounds": 0,
        },
    )
    db.add(task)
    db.flush()
    db.add(WorkflowEvent(task_id=task.id, event_type="queued", stage="queued", status="queued", payload=_event_payload(task)))
    try:
        db.commit()
        db.refresh(task)
    except SQLAlchemyError as error:
        db.rollback()
        logger.exception("Could not persist task")
        raise HTTPException(status_code=503, detail="Task storage is temporarily unavailable") from error

    try:
        process_task.apply_async(args=[task.id], task_id=task.id)
    except Exception as error:
        logger.exception("Could not enqueue task %s", task.id)
        task.status = "queue_failed"
        task.current_stage = "queue_failed"
        task.workflow_state = {
            **(task.workflow_state or {}),
            "queue_error": "The task was saved, but the worker queue is unavailable.",
        }
        db.add(WorkflowEvent(task_id=task.id, event_type="queue_failed", stage="queue_failed", status="queue_failed", payload=_event_payload(task)))
        try:
            db.commit()
        except SQLAlchemyError as persistence_error:
            db.rollback()
            logger.exception("Could not persist queue failure for task %s", task.id)
            raise HTTPException(
                status_code=503,
                detail="The task was saved, but its queue status could not be updated.",
            ) from persistence_error
        raise HTTPException(
            status_code=503,
            detail=f"Task {task.id} was saved but could not be queued. Check the task status before retrying.",
        ) from error
    return task


@app.get("/tasks", response_model=list[TaskSummary], dependencies=[Depends(require_api_auth)])
def list_tasks(limit: int = 30, user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    # Select JSON fields individually: workflow_state can hold a large repository snapshot.
    rows = db.execute(
        select(
            Task.id, Task.repository, Task.description, Task.status, Task.current_stage, Task.created_at,
            Task.workflow_state["pr_url"].as_string(), Task.workflow_state["checks_passed"].as_boolean(),
        ).where(Task.owner_id == user_id).order_by(Task.created_at.desc()).limit(max(1, min(limit, 100)))
    ).all()
    return [
        TaskSummary(id=r[0], repository=r[1], description=r[2][:200], status=r[3], current_stage=r[4], created_at=r[5], pr_url=r[6], checks_passed=r[7])
        for r in rows
    ]


@app.get("/tasks/{task_id}", response_model=TaskRead, dependencies=[Depends(require_api_auth)])
def get_task(task_id: str, user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    task = _owned_task(db, task_id, user_id)
    return task


@app.post("/tasks/{task_id}/resume", response_model=TaskRead, status_code=202, dependencies=[Depends(require_api_auth)])
def resume_task(task_id: str, user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    task = _owned_task(db, task_id, user_id, for_update=True)
    workflow_state = task.workflow_state or {}
    completed = workflow_state.get("completed_stages") or []
    can_retry_early_failure = task.status == "failed" and task.current_stage == "failed" and not completed
    can_resume_failure = task.status in {"failed", "queue_failed"} and not can_retry_early_failure
    if task.status != "awaiting_integrations" and not can_retry_early_failure and not can_resume_failure:
        raise HTTPException(status_code=409, detail="Only paused or failed tasks can be resumed")

    task.status = "queued"
    if can_retry_early_failure:
        task.current_stage = "queued"
    elif can_resume_failure and task.current_stage in {"failed", "queue_failed"}:
        # Continue after the last stage that completed instead of starting over.
        last = completed[-1] if completed else "queued"
        task.current_stage = "security_agent" if last == "draft_pull_request" else last
    task.workflow_state = {
        key: value for key, value in workflow_state.items()
        if key not in {"queue_error", "error", "pause_reason"}
    }
    db.add(WorkflowEvent(task_id=task.id, event_type="retried" if can_retry_early_failure else "resumed", stage=task.current_stage, status="queued", payload=_event_payload(task)))
    db.commit()
    db.refresh(task)

    try:
        process_task.apply_async(
            args=[task.id],
            task_id=f"{task.id}-resume-{uuid4().hex}",
        )
    except Exception as error:
        logger.exception("Could not re-enqueue task %s", task.id)
        task.status = "awaiting_integrations"
        task.workflow_state = {
            **(task.workflow_state or {}),
            "queue_error": "The task could not be resumed because the worker queue is unavailable.",
        }
        db.add(WorkflowEvent(task_id=task.id, event_type="resume_queue_failed", stage=task.current_stage, status="awaiting_integrations", payload=_event_payload(task)))
        try:
            db.commit()
        except SQLAlchemyError as persistence_error:
            db.rollback()
            logger.exception("Could not persist resume failure for task %s", task.id)
            raise HTTPException(
                status_code=503,
                detail="The task could not be queued, and its state could not be restored.",
            ) from persistence_error
        raise HTTPException(status_code=503, detail="The worker queue is unavailable") from error
    return task


@app.post("/tasks/{task_id}/approve-plan", response_model=TaskRead, status_code=202, dependencies=[Depends(require_api_auth)])
def approve_plan(task_id: str, user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    task = _owned_task(db, task_id, user_id, for_update=True)
    if task.status != "awaiting_plan_approval":
        raise HTTPException(status_code=409, detail="Task is not waiting for plan approval")
    task.workflow_state = {**(task.workflow_state or {}), "plan_approved": True}
    task.status = "queued"
    task.current_stage = "plan_approval"
    db.add(WorkflowEvent(task_id=task.id, event_type="plan_approved", stage="plan_approval", status="queued", payload=_event_payload(task)))
    db.commit()
    db.refresh(task)
    try:
        process_task.apply_async(args=[task.id], task_id=f"{task.id}-approved-{uuid4().hex}")
    except Exception as error:
        logger.exception("Could not enqueue approved task %s", task.id)
        task.status = "queue_failed"
        task.workflow_state = {**(task.workflow_state or {}), "queue_error": "Approved task could not be queued."}
        db.add(WorkflowEvent(task_id=task.id, event_type="queue_failed", stage="plan_approval", status="queue_failed", payload=_event_payload(task)))
        db.commit()
        raise HTTPException(status_code=503, detail="The worker queue is unavailable") from error
    return task


def _requeue(db: Session, task: Task, event_type: str, stage: str, updates: dict, suffix: str) -> Task:
    task.workflow_state = {**(task.workflow_state or {}), **updates}
    task.status = "queued"
    task.current_stage = stage
    db.add(WorkflowEvent(task_id=task.id, event_type=event_type, stage=stage, status="queued", payload=_event_payload(task)))
    db.commit()
    db.refresh(task)
    try:
        process_task.apply_async(args=[task.id], task_id=f"{task.id}-{suffix}-{uuid4().hex}")
    except Exception as error:
        logger.exception("Could not enqueue task %s", task.id)
        task.status = "queue_failed"
        task.workflow_state = {**(task.workflow_state or {}), "queue_error": "The task could not be queued."}
        db.add(WorkflowEvent(task_id=task.id, event_type="queue_failed", stage=stage, status="queue_failed", payload=_event_payload(task)))
        db.commit()
        raise HTTPException(status_code=503, detail="The worker queue is unavailable") from error
    return task


@app.post("/tasks/{task_id}/approve-pr", response_model=TaskRead, status_code=202, dependencies=[Depends(require_api_auth)])
def approve_pr(task_id: str, user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    task = _owned_task(db, task_id, user_id, for_update=True)
    if task.status != "awaiting_pr_approval":
        raise HTTPException(status_code=409, detail="Task is not waiting for pull request approval")
    return _requeue(db, task, "pr_approved", "pr_approval", {"pr_approved": True}, "pr-approved")


@app.post("/tasks/{task_id}/request-changes", response_model=TaskRead, status_code=202, dependencies=[Depends(require_api_auth)])
def request_changes(task_id: str, payload: ChangeRequest, user_id: str = Depends(require_user_id), db: Session = Depends(get_db)):
    task = _owned_task(db, task_id, user_id, for_update=True)
    if task.status != "awaiting_pr_approval":
        raise HTTPException(status_code=409, detail="Task is not waiting for pull request approval")
    updates = {
        "human_feedback": payload.feedback, "pr_approved": False, "debug_attempts": 0, "review_rounds": 0,
        "checks_passed": None, "change_review": None,
    }
    return _requeue(db, task, "changes_requested_by_user", "human_changes", updates, "revise")


@app.get("/tasks/{task_id}/events", dependencies=[Depends(require_api_auth)])
def task_events(task_id: str, request: Request, user_id: str = Depends(require_user_id), after: int = 0):
    with SessionLocal() as session:
        _owned_task(session, task_id, user_id)

    async def stream():
        cursor = max(after, 0)
        while True:
            with SessionLocal() as session:
                events = session.scalars(
                    select(WorkflowEvent).where(WorkflowEvent.task_id == task_id, WorkflowEvent.id > cursor)
                    .order_by(WorkflowEvent.id).limit(100)
                ).all()
                task = session.get(Task, task_id)
                serialized_events = []
                for item in events:
                    cursor = item.id
                    body = {**(item.payload or {}), "event": item.event_type, "stage": item.stage, "status": item.status}
                    serialized_events.append(f"id: {item.id}\nevent: progress\ndata: {json.dumps(body, separators=(',', ':'))}\n\n")
                terminal = task is None or task.owner_id != user_id or task.status in {"completed", "failed", "needs_help", "awaiting_human_review", "checks_failed", "changes_requested", "security_blocked", "queue_failed"}
            for event in serialized_events:
                yield event
            if terminal:
                yield "event: close\ndata: {}\n\n"
                break
            if await request.is_disconnected():
                break
            if not events:
                yield ": keep-alive\n\n"
                await asyncio.sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
