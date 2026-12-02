"""Validated input/output shapes shared by the engineering agents."""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class FileChange(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    operation: Literal["create", "update", "delete"]
    mode: Literal["100644", "100755"] = "100644"
    content: str | None = Field(default=None, max_length=100_000)
    rationale: str = Field(min_length=1, max_length=2_000)

    @field_validator("path")
    @classmethod
    def repository_relative_path(cls, value: str) -> str:
        value = value.strip()
        if (
            not value
            or value.startswith(("/", "\\"))
            or "\\" in value
            or re.match(r"^[A-Za-z]:", value)
            or any(part in {"", ".", ".."} for part in value.split("/"))
            or any(part.lower() == ".git" for part in value.split("/"))
        ):
            raise ValueError("File paths must be normalized paths inside the repository")
        return value

    @model_validator(mode="after")
    def content_matches_operation(self) -> "FileChange":
        if self.operation in {"create", "update"} and self.content is None:
            raise ValueError("Create and update changes require complete file content")
        if self.operation == "delete" and self.content is not None:
            raise ValueError("Delete changes must not include file content")
        return self


class PlannerResult(BaseModel):
    goal: str = Field(min_length=1)
    plan: list[str] = Field(min_length=1, max_length=12)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=20)
    risks: list[str] = Field(default_factory=list, max_length=12)


class Subtask(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    role: Literal["coding_agent", "test_agent", "review_agent", "security_agent"]
    title: str = Field(min_length=1, max_length=200)
    objective: str = Field(min_length=1, max_length=2_000)
    depends_on: list[str] = Field(default_factory=list, max_length=12)


class DecomposerResult(BaseModel):
    subtasks: list[Subtask] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def dependencies_are_valid(self) -> "DecomposerResult":
        ids = [subtask.id for subtask in self.subtasks]
        if len(ids) != len(set(ids)):
            raise ValueError("Subtask IDs must be unique")
        id_set = set(ids)
        edges: dict[str, list[str]] = {}
        for subtask in self.subtasks:
            if subtask.id in subtask.depends_on or not set(subtask.depends_on) <= id_set:
                raise ValueError("Subtask dependencies must refer to other known subtasks")
            edges[subtask.id] = list(subtask.depends_on)
        visited: set[str] = set()
        visiting: set[str] = set()

        def visit(subtask_id: str) -> None:
            if subtask_id in visiting:
                raise ValueError("Subtask dependencies cannot contain cycles")
            if subtask_id in visited:
                return
            visiting.add(subtask_id)
            for dependency in edges[subtask_id]:
                visit(dependency)
            visiting.remove(subtask_id)
            visited.add(subtask_id)

        for subtask_id in ids:
            visit(subtask_id)
        return self


class CodingResult(BaseModel):
    summary: str = Field(min_length=1)
    file_changes: list[FileChange] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def unique_files(self) -> "CodingResult":
        require_unique_paths(self.file_changes)
        return self


class TestResult(BaseModel):
    test_plan: list[str] = Field(min_length=1, max_length=20)
    test_changes: list[FileChange] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def unique_files(self) -> "TestResult":
        require_unique_paths(self.test_changes)
        return self


class ReviewFinding(BaseModel):
    severity: Literal["critical", "high", "medium", "low", "info"]
    path: str | None = None
    finding: str = Field(min_length=1, max_length=2_000)
    recommendation: str = Field(min_length=1, max_length=2_000)


class ReviewResult(BaseModel):
    approved: bool
    findings: list[ReviewFinding] = Field(default_factory=list, max_length=50)


class DebugResult(BaseModel):
    root_cause: str = Field(min_length=1)
    file_changes: list[FileChange] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def unique_files(self) -> "DebugResult":
        require_unique_paths(self.file_changes)
        return self


class SecurityResult(BaseModel):
    risk_level: Literal["critical", "high", "medium", "low", "none"]
    findings: list[ReviewFinding] = Field(default_factory=list, max_length=50)


def require_unique_paths(changes: list[FileChange]) -> None:
    paths = [change.path for change in changes]
    if len(paths) != len(set(paths)):
        raise ValueError("A response may change each file path only once")
