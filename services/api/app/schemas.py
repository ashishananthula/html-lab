from datetime import datetime
import re
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

_REPOSITORY_SEGMENT = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")


def normalize_github_repository(value: str) -> str:
    """Accept owner/repo or an HTTPS GitHub URL and return a clone URL."""
    value = value.strip()
    if not value:
        raise ValueError("Repository is required")

    if "://" in value:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Use a public GitHub HTTPS URL or owner/repository")
        path = parsed.path.strip("/")
    else:
        path = value

    parts = path.split("/")
    if len(parts) != 2:
        raise ValueError("Repository must be owner/repository or a GitHub repository URL")

    owner, name = parts
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not _REPOSITORY_SEGMENT.fullmatch(owner) or not _REPOSITORY_SEGMENT.fullmatch(name):
        raise ValueError("Repository owner and name contain unsupported characters")

    return f"https://github.com/{owner}/{name}"


class TaskCreate(BaseModel):
    repository: str = Field(min_length=1, max_length=500)
    description: str = Field(min_length=1, max_length=10_000)
    require_plan_approval: bool = False
    require_pr_approval: bool = True

    @field_validator("repository")
    @classmethod
    def validate_repository(cls, value: str) -> str:
        return normalize_github_repository(value)

    @field_validator("description", mode="before")
    @classmethod
    def trim_description(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("Task description is required")
        return value


class GitHubRepositoryAccessInput(BaseModel):
    repository: str = Field(min_length=3, max_length=300)
    installation_id: int = Field(gt=0)
    can_write: bool = False


class GitHubUserSync(BaseModel):
    github_user_id: str = Field(min_length=1, max_length=32)
    github_login: str = Field(min_length=1, max_length=100)
    repositories: list[GitHubRepositoryAccessInput] = Field(max_length=5000)


class TaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    repository: str
    description: str
    status: str
    current_stage: str
    workflow_state: dict
    created_at: datetime


class ChangeRequest(BaseModel):
    feedback: str = Field(min_length=1, max_length=4_000)

    @field_validator("feedback")
    @classmethod
    def trim_feedback(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Feedback is required")
        return value


class TaskSummary(BaseModel):
    id: str
    repository: str
    description: str
    status: str
    current_stage: str
    created_at: datetime
    pr_url: str | None = None
    checks_passed: bool | None = None
