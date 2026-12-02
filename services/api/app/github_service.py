"""GitHub API boundary for repository snapshots and draft pull requests."""

import base64
import io
import time
import re
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from app.config import settings
from app.db import SessionLocal
from app.models import UserRepositoryAccess

MAX_REPOSITORY_ARCHIVE_BYTES = 150 * 1024 * 1024
MAX_REPOSITORY_CHECKOUT_BYTES = 300 * 1024 * 1024


class GitHubIntegrationError(RuntimeError):
    pass


class GitHubService:
    def __init__(self) -> None:
        self.api_url = settings.github_api_url.rstrip("/")
        self._installation_tokens: dict[str, str] = {}

    def _client(
        self,
        repository: str | None = None,
        owner_id: str | None = None,
        require_write: bool = False,
    ) -> httpx.Client:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ForgeFlow",
        }
        if repository and not owner_id:
            raise GitHubIntegrationError("This task is not bound to an authenticated GitHub user")
        token = self._access_token(repository, owner_id, require_write) if repository and owner_id else ""
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return httpx.Client(base_url=self.api_url, headers=headers, timeout=httpx.Timeout(45, connect=10), follow_redirects=True)

    def _access_token(self, repository: str, owner_id: str, require_write: bool = False) -> str:
        if not settings.github_app_is_configured:
            raise GitHubIntegrationError("GitHub App credentials are required for user-scoped repository access")
        owner, repo = self._owner_repo(repository)
        repository_key = f"{owner}/{repo}".lower()
        cache_key = f"{owner_id}:{repository_key}"
        if cache_key in self._installation_tokens:
            return self._installation_tokens[cache_key]
        with SessionLocal() as session:
            access = session.get(UserRepositoryAccess, (owner_id, repository_key))
            if access is None:
                raise GitHubIntegrationError("This GitHub account has not connected the requested repository")
            if require_write and not access.can_write:
                raise GitHubIntegrationError("Your connected GitHub account does not have write access to this repository")
            installation_id = access.installation_id
        try:
            private_key = base64.b64decode(
                settings.github_app_private_key_base64.get_secret_value(), validate=True
            ).decode("utf-8")
            now = int(time.time())
            app_jwt = jwt.encode(
                {"iat": now - 60, "exp": now + 540, "iss": settings.github_app_id.strip()},
                private_key,
                algorithm="RS256",
            )
            app_headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ForgeFlow",
                "Authorization": f"Bearer {app_jwt}",
            }
            with httpx.Client(
                base_url=self.api_url,
                headers=app_headers,
                timeout=httpx.Timeout(30, connect=10),
            ) as client:
                token_response = client.post(
                    f"/app/installations/{installation_id}/access_tokens",
                    json={
                        "repositories": [repo],
                        "permissions": {"contents": "write", "pull_requests": "write"},
                    },
                )
                self._raise_response(token_response)
                token = token_response.json().get("token")
                if not isinstance(token, str) or not token:
                    raise GitHubIntegrationError("GitHub did not issue an installation access token")
                self._installation_tokens[cache_key] = token
                return token
        except GitHubIntegrationError:
            raise
        except (httpx.HTTPError, ValueError, TypeError, jwt.PyJWTError) as error:
            raise GitHubIntegrationError("Could not authenticate with the configured GitHub App") from error

    @staticmethod
    def _owner_repo(repository: str) -> tuple[str, str]:
        match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", repository)
        if not match:
            raise GitHubIntegrationError("Repository URL is not a normalized GitHub repository")
        return match.group(1), match.group(2).removesuffix(".git")

    @staticmethod
    def _raise_response(response: httpx.Response) -> None:
        if response.is_error:
            detail = "GitHub request failed"
            try:
                message = response.json().get("message")
                if isinstance(message, str):
                    detail = message[:300]
            except (ValueError, AttributeError):
                pass
            if response.status_code == 404:
                detail = "Repository or GitHub resource was not found, or credentials do not grant access"
            raise GitHubIntegrationError(f"{detail} (HTTP {response.status_code})")

    def download_archive(self, repository: str, branch: str, owner_id: str | None = None) -> bytes:
        owner, repo = self._owner_repo(repository)
        try:
            with self._client(repository, owner_id) as client:
                chunks: list[bytes] = []
                archive_size = 0
                with client.stream("GET", f"/repos/{owner}/{repo}/zipball/{quote(branch, safe='')}") as response:
                    self._raise_response(response)
                    for chunk in response.iter_bytes():
                        archive_size += len(chunk)
                        if archive_size > MAX_REPOSITORY_ARCHIVE_BYTES:
                            raise GitHubIntegrationError("Repository archive exceeds the 150 MiB checkout limit")
                        chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError as error:
            raise GitHubIntegrationError("GitHub repository archive could not be downloaded") from error

    @staticmethod
    def extract_archive(archive_bytes: bytes, destination: Path) -> int:
        written = 0
        total_bytes = 0
        try:
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    pieces = info.filename.split("/", 1)
                    if len(pieces) != 2:
                        continue
                    relative = PurePosixPath(pieces[1])
                    if relative.is_absolute() or any(part in {"", ".", "..", ".git"} for part in relative.parts):
                        continue
                    if stat.S_ISLNK(info.external_attr >> 16):
                        raise GitHubIntegrationError("Repository symlinks are not supported by the starter sandbox")
                    # Bound the expanded checkout as a whole. A smaller
                    # per-file cap rejects legitimate large assets even when
                    # the repository remains within the total resource limit.
                    if written >= 20_000 or total_bytes + info.file_size > MAX_REPOSITORY_CHECKOUT_BYTES:
                        raise GitHubIntegrationError("Repository exceeds the sandbox checkout size or file-count limit")
                    target = destination.joinpath(*relative.parts).resolve()
                    if destination.resolve() not in target.parents:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, target.open("wb") as output:
                        while chunk := source.read(1024 * 1024):
                            output.write(chunk)
                    source_mode = stat.S_IMODE(info.external_attr >> 16)
                    target.chmod(0o777 if source_mode & 0o111 else 0o666)
                    total_bytes += info.file_size
                    written += 1
        except GitHubIntegrationError:
            raise
        except (zipfile.BadZipFile, OSError, RuntimeError) as error:
            raise GitHubIntegrationError("GitHub returned an unreadable repository archive") from error
        if written == 0:
            raise GitHubIntegrationError("The repository archive contained no usable files")
        return written

    def fetch_snapshot(self, repository: str, owner_id: str | None = None) -> dict[str, Any]:
        owner, repo = self._owner_repo(repository)
        try:
            with self._client(repository, owner_id) as client:
                metadata_response = client.get(f"/repos/{owner}/{repo}")
                self._raise_response(metadata_response)
                metadata = metadata_response.json()
                branch = metadata.get("default_branch")
                if not isinstance(branch, str) or not branch:
                    branch = "main"
                ref_response = client.get(f"/repos/{owner}/{repo}/git/ref/heads/{quote(branch, safe='')}")
                if ref_response.status_code in {404, 409}:
                    detail = str(ref_response.json().get("message", "")).lower()
                    if "empty" in detail or (ref_response.status_code == 409 and not detail):
                        return {"default_branch": branch, "base_sha": "", "files": [], "source": "github_empty_repository", "is_empty": True}
                self._raise_response(ref_response)
                base_sha = ref_response.json().get("object", {}).get("sha")
                if not isinstance(base_sha, str) or not base_sha:
                    raise GitHubIntegrationError("GitHub repository default branch has no commit")
                archive_bytes = self.download_archive(repository, base_sha, owner_id)
        except httpx.HTTPError as error:
            raise GitHubIntegrationError("GitHub repository could not be reached") from error

        candidates: list[dict[str, str]] = []
        candidate_bytes = 0
        try:
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    parts = info.filename.split("/", 1)
                    if len(parts) != 2:
                        continue
                    path = parts[1]
                    if path.startswith(".git/") or ".git/" in path or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")):
                        continue
                    if info.file_size > 64_000 or candidate_bytes + info.file_size > 2_000_000 or len(candidates) >= 500:
                        continue
                    content = archive.read(info)
                    try:
                        decoded = content.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    if "\x00" in decoded:
                        continue
                    candidate_bytes += len(content)
                    candidates.append({"path": path, "content": decoded})
        except (zipfile.BadZipFile, OSError) as error:
            raise GitHubIntegrationError("GitHub returned an unreadable repository archive") from error
        candidates.sort(key=lambda item: self._context_priority(item["path"]))
        files: list[dict[str, str]] = []
        total_bytes = 0
        for item in candidates:
            content_size = len(item["content"].encode("utf-8"))
            if len(files) >= 140 or total_bytes + content_size > 350_000:
                continue
            files.append(item)
            total_bytes += content_size
        if not files:
            raise GitHubIntegrationError("No readable text files were found within the repository context limits")
        return {"default_branch": branch, "base_sha": base_sha, "files": files, "source": "github_archive", "is_empty": False}

    @staticmethod
    def _context_priority(path: str) -> tuple[int, int, str]:
        name = path.rsplit("/", 1)[-1].lower()
        if name in {"readme.md", "pyproject.toml", "package.json", "tsconfig.json", "cargo.toml", "go.mod", "pom.xml"}:
            priority = 0
        elif name in {"package-lock.json", "requirements.txt", "pytest.ini", "dockerfile"}:
            priority = 1
        elif path.startswith(("src/", "app/", "apps/", "services/", "tests/", "test/")):
            priority = 2
        else:
            priority = 3
        return priority, path.count("/"), path

    def create_draft_pr(self, repository: str, task_id: str, description: str, changes: list[dict[str, Any]], base_branch: str, base_sha: str | None = None, owner_id: str | None = None, base_is_empty: bool = False) -> dict[str, str]:
        if owner_id is None:
            raise GitHubIntegrationError("A connected GitHub account is required to open a pull request")
        if not changes:
            raise GitHubIntegrationError("No file changes are available to commit")
        owner, repo = self._owner_repo(repository)
        branch = f"forgeflow/{task_id}"
        api = f"/repos/{owner}/{repo}"
        with self._client(repository, owner_id, require_write=True) as client:
            existing_response = client.get(f"{api}/pulls", params={"head": f"{owner}:{branch}", "state": "all"})
            self._raise_response(existing_response)
            existing_prs = existing_response.json()
            if existing_prs:
                existing_pr = existing_prs[0]
                if existing_pr.get("state") == "open":
                    return {"pr_url": existing_pr["html_url"], "branch": branch, "commit_sha": existing_pr["head"]["sha"]}
                raise GitHubIntegrationError("A closed pull request already exists for this task branch")

            if not base_sha and base_is_empty:
                existing_base = client.get(f"{api}/git/ref/heads/{quote(base_branch, safe='')}")
                if existing_base.status_code == 200:
                    base_sha = existing_base.json()["object"]["sha"]
                else:
                    empty_blob = client.post(f"{api}/git/blobs", json={"content": "", "encoding": "utf-8"})
                    self._raise_response(empty_blob)
                    initial_tree = client.post(f"{api}/git/trees", json={"tree": [{"path": ".gitkeep", "mode": "100644", "type": "blob", "sha": empty_blob.json()["sha"]}]})
                    self._raise_response(initial_tree)
                    initial_commit = client.post(f"{api}/git/commits", json={"message": "Initialize repository for ForgeFlow task", "tree": initial_tree.json()["sha"], "parents": []})
                    self._raise_response(initial_commit)
                    base_sha = initial_commit.json()["sha"]
                    initial_ref = client.post(f"{api}/git/refs", json={"ref": f"refs/heads/{base_branch}", "sha": base_sha})
                    if initial_ref.status_code == 422:
                        existing_base = client.get(f"{api}/git/ref/heads/{quote(base_branch, safe='')}")
                        self._raise_response(existing_base)
                        base_sha = existing_base.json()["object"]["sha"]
                    else:
                        self._raise_response(initial_ref)
            elif not base_sha:
                base_ref_response = client.get(f"{api}/git/ref/heads/{quote(base_branch, safe='')}")
                self._raise_response(base_ref_response)
                base_sha = base_ref_response.json()["object"]["sha"]
            commit_response = client.get(f"{api}/git/commits/{base_sha}")
            self._raise_response(commit_response)
            base_tree = commit_response.json()["tree"]["sha"]

            tree_entries = []
            for change in changes:
                path = str(change.get("path", ""))
                parts = path.split("/")
                operation = change.get("operation")
                if not path or path.startswith("/") or "\\" in path or any(part in {"", ".", ".."} or part.lower() == ".git" for part in parts):
                    raise GitHubIntegrationError("Agent returned an invalid repository-relative file path")
                mode = change.get("mode", "100644")
                if mode not in {"100644", "100755"}:
                    raise GitHubIntegrationError("Agent returned an unsupported file mode")
                entry: dict[str, Any] = {"path": path, "mode": mode, "type": "blob"}
                if operation == "delete":
                    entry["sha"] = None
                elif operation in {"create", "update"} and isinstance(change.get("content"), str):
                    blob = client.post(f"{api}/git/blobs", json={
                        "content": base64.b64encode(change["content"].encode("utf-8")).decode("ascii"),
                        "encoding": "base64",
                    })
                    self._raise_response(blob)
                    entry["sha"] = blob.json()["sha"]
                else:
                    raise GitHubIntegrationError("Agent returned an invalid file operation")
                tree_entries.append(entry)

            tree_response = client.post(f"{api}/git/trees", json={"base_tree": base_tree, "tree": tree_entries})
            self._raise_response(tree_response)
            new_tree = tree_response.json()["sha"]
            if new_tree == base_tree:
                raise GitHubIntegrationError("The proposed changes do not differ from the current base branch")
            message = f"ForgeFlow: {description.strip()[:120]}"
            new_commit_response = client.post(f"{api}/git/commits", json={"message": message, "tree": new_tree, "parents": [base_sha]})
            self._raise_response(new_commit_response)
            new_commit = new_commit_response.json()["sha"]
            ref_response = client.post(f"{api}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": new_commit})
            if ref_response.status_code == 422:
                existing_ref = client.get(f"{api}/git/ref/heads/{quote(branch, safe='')}")
                self._raise_response(existing_ref)
                existing_sha = existing_ref.json()["object"]["sha"]
                existing_commit = client.get(f"{api}/git/commits/{existing_sha}")
                self._raise_response(existing_commit)
                if existing_commit.json().get("tree", {}).get("sha") != new_tree:
                    raise GitHubIntegrationError("The task branch already exists with different changes; resolve it before retrying")
                new_commit = existing_sha
            else:
                self._raise_response(ref_response)
            pr_response = client.post(f"{api}/pulls", json={
                "title": f"ForgeFlow: {description.strip()[:180]}",
                "head": branch,
                "base": base_branch,
                "body": f"Draft pull request created by ForgeFlow for task `{task_id}`.\n\n{description.strip()}",
                "draft": True,
            })
            self._raise_response(pr_response)
            pull_request = pr_response.json()
        return {"pr_url": pull_request["html_url"], "branch": branch, "commit_sha": new_commit}
