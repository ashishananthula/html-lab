"""Readable diffs and heuristic risk notes shown before a pull request is opened."""

import difflib
from typing import Any

MAX_DIFF_LINES_PER_FILE = 300
MAX_DIFF_LINES_TOTAL = 1500
LARGE_CHANGE_LINES = 300

_SENSITIVE = (
    (".github/workflows/", "changes CI workflows, which run with repository secrets"),
    ("dockerfile", "changes a Dockerfile (build and runtime environment)"),
    ("docker-compose", "changes container orchestration"),
    ("compose.y", "changes container orchestration"),
    (".env", "touches environment/secret configuration"),
    ("secret", "touches a path that looks secret-related"),
    ("auth", "touches authentication-related code"),
    ("package.json", "changes package manifest (dependencies or scripts)"),
    ("requirements", "changes Python dependencies"),
    ("pyproject.toml", "changes Python project/dependency configuration"),
    ("package-lock.json", "changes the dependency lockfile"),
)


def _split(text: str) -> list[str]:
    return text.splitlines()


def build_change_review(
    file_changes: list[dict[str, Any]],
    repository_files: list[dict[str, Any]] | None,
    checks_passed: bool | None = None,
    security_risk: str | None = None,
) -> dict[str, Any]:
    originals = {
        item["path"]: item["content"]
        for item in repository_files or []
        if isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("content"), str)
    }
    files: list[dict[str, Any]] = []
    risks: list[str] = []
    total_lines_used = 0
    total_added = total_removed = 0

    for change in file_changes:
        path = str(change.get("path", ""))
        operation = change.get("operation", "update")
        original = originals.get(path)
        new_content = "" if operation == "delete" else str(change.get("content") or "")
        old_lines = _split(original or "")
        new_lines = _split(new_content)
        diff = list(difflib.unified_diff(old_lines, new_lines, f"a/{path}", f"b/{path}", lineterm="", n=3))
        added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
        total_added += added
        total_removed += removed

        budget = max(0, min(MAX_DIFF_LINES_PER_FILE, MAX_DIFF_LINES_TOTAL - total_lines_used))
        truncated = len(diff) > budget
        shown = diff[:budget]
        total_lines_used += len(shown)

        notes: list[str] = []
        if operation == "update" and original is None:
            notes.append("original file was not in the repository snapshot; diff shows the full new content")
        if operation == "delete":
            risks.append(f"{path}: deletes the file")
        if added + removed >= LARGE_CHANGE_LINES:
            risks.append(f"{path}: large change ({added} added, {removed} removed)")
        lowered = path.lower()
        for needle, message in _SENSITIVE:
            if needle in lowered:
                risks.append(f"{path}: {message}")
                break
        files.append({
            "path": path, "operation": operation, "added": added, "removed": removed,
            "diff": "\n".join(shown), "truncated": truncated, "notes": notes,
        })

    if checks_passed is not True:
        risks.insert(0, "Sandbox checks did not pass" if checks_passed is False else "Sandbox checks did not report a result")
    if security_risk in {"medium", "high", "critical"}:
        risks.insert(0, f"Security review rated this change {security_risk} risk")
    risks = list(dict.fromkeys(risks))

    return {
        "summary": f"{len(files)} file(s) changed: +{total_added} / -{total_removed} lines",
        "files": files,
        "risks": risks,
        "files_changed": len(files),
        "lines_added": total_added,
        "lines_removed": total_removed,
    }
