"""Resource-bounded gVisor runner for repository checks.

The configured Docker endpoint must belong to a dedicated sandbox daemon. This
worker never mounts the Docker socket into a sandbox container and never passes
GitHub or LLM credentials to it.
"""

import json
import io
import logging
import os
import shlex
import tempfile
import tarfile
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

import docker
from docker.errors import DockerException

from app.config import settings
from app.github_service import GitHubIntegrationError, GitHubService

logger = logging.getLogger(__name__)


class SandboxIntegrationError(RuntimeError):
    pass


class SandboxRunner:
    def run(self, state: dict[str, Any]) -> dict[str, Any]:
        context = state.get("repository_context") or {}
        repository_is_empty = bool(context.get("is_empty"))
        if not context.get("files") and not repository_is_empty:
            return {"workflow_status": "awaiting_integrations", "pending_integrations": ["GitHub repository checkout"], "pause_reason": "Repository files are not available"}
        if not settings.sandbox_docker_host:
            return {"workflow_status": "awaiting_integrations", "pending_integrations": ["dedicated Docker sandbox daemon with gVisor runsc"], "pause_reason": "SANDBOX_DOCKER_HOST is not configured"}

        client = None
        try:
            tls_config = None
            if settings.sandbox_docker_cert_path:
                cert_dir = settings.sandbox_docker_cert_path
                tls_config = docker.tls.TLSConfig(
                    client_cert=(os.path.join(cert_dir, "cert.pem"), os.path.join(cert_dir, "key.pem")),
                    ca_cert=os.path.join(cert_dir, "ca.pem"),
                    verify=True,
                )
            client = docker.DockerClient(base_url=settings.sandbox_docker_host, timeout=settings.sandbox_timeout_seconds + 30, tls=tls_config)
            client.ping()
            runtimes = client.info().get("Runtimes", {})
            if settings.sandbox_runtime not in runtimes:
                raise SandboxIntegrationError(f"Sandbox runtime {settings.sandbox_runtime!r} is unavailable on the configured daemon")
            image = client.images.get(settings.sandbox_image)
        except SandboxIntegrationError as error:
            logger.warning("Sandbox integration is unavailable for task %s: %s", state.get("task_id"), error)
            if client is not None:
                client.close()
            return {"workflow_status": "awaiting_integrations", "pending_integrations": ["dedicated Docker daemon configured with gVisor runsc"], "pause_reason": str(error)}
        except (DockerException, KeyError) as error:
            logger.exception("Sandbox daemon or image check failed for task %s", state.get("task_id"))
            if client is not None:
                client.close()
            detail = " ".join(str(error).split())[:400]
            reason = f"Sandbox daemon or image check failed ({type(error).__name__})"
            if detail:
                reason = f"{reason}: {detail}"
            return {"workflow_status": "awaiting_integrations", "pending_integrations": ["reachable sandbox daemon and prebuilt sandbox image"], "pause_reason": reason}

        with tempfile.TemporaryDirectory(prefix="forgeflow-task-") as directory:
            root = Path(directory).resolve()
            try:
                if repository_is_empty:
                    checkout_files = 0
                else:
                    archive_ref = state.get("base_commit_sha") or state.get("base_branch", "main")
                    archive_bytes = GitHubService().download_archive(
                        state["repository"], archive_ref, state.get("owner_id")
                    )
                    checkout_files = GitHubService.extract_archive(archive_bytes, root)
            except GitHubIntegrationError as error:
                client.close()
                return {"workflow_status": "awaiting_integrations", "pending_integrations": ["GitHub repository archive access"], "pause_reason": str(error)}
            if (root / ".gitmodules").exists():
                client.close()
                return {"workflow_status": "awaiting_integrations", "pending_integrations": ["Git submodule checkout support"], "pause_reason": "This starter runner does not yet materialize Git submodules"}
            if self._contains_lfs_pointers(root):
                client.close()
                return {"workflow_status": "awaiting_integrations", "pending_integrations": ["Git LFS checkout support"], "pause_reason": "This starter runner does not yet download Git LFS objects"}

            for change in state.get("file_changes", []):
                relative = PurePosixPath(str(change.get("path", "")))
                if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} or part.lower() == ".git" for part in relative.parts):
                    continue
                destination = root.joinpath(*relative.parts).resolve()
                if root not in destination.parents:
                    continue
                if change.get("operation") == "delete":
                    destination.unlink(missing_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(str(change.get("content", "")), encoding="utf-8")
                    destination.chmod(0o777 if change.get("mode") == "100755" else 0o666)

            node_pause = self._node_dependency_pause(root)
            if node_pause:
                client.close()
                return {"workflow_status": "awaiting_integrations", "pending_integrations": ["locked Node dependencies and permitted dependency installation"], "pause_reason": node_pause}
            commands = self._commands(root)
            if not commands:
                client.close()
                if (root / "package.json").exists() and not settings.sandbox_network_enabled:
                    reason = "Node dependencies are unavailable; enable sandbox dependency networking or provide a preloaded workspace"
                    pending = ["Node dependency installation or preloaded dependencies"]
                else:
                    reason = "No supported project check command was detected for the starter sandbox image"
                    pending = ["sandbox image and check commands for this repository ecosystem"]
                return {"workflow_status": "awaiting_integrations", "pending_integrations": pending, "pause_reason": reason}

            workspace_archive = self._archive_workspace(root)
            task_suffix = uuid.uuid4().hex[:12]
            task_network = None
            install_network = None
            container = None
            checks: list[dict[str, Any]] = []
            stalled = False
            try:
                task_label = f"forgeflow.task_id={state['task_id']}"
                for stale_container in client.containers.list(all=True, filters={"label": task_label}):
                    stale_container.remove(force=True)
                for stale_network in client.networks.list(filters={"label": task_label}):
                    stale_network.remove()
                labels = {"forgeflow.task_id": state["task_id"]}
                task_network = client.networks.create(f"forgeflow-{task_suffix}", driver="bridge", internal=True, labels=labels)
                container = client.containers.create(
                    image=image.id,
                    command=["/bin/sh", "-lc", "sleep infinity"],
                    working_dir="/workspace",
                    runtime=settings.sandbox_runtime,
                    network=task_network.name,
                    # Docker's archive API rejects put_archive when the
                    # container rootfs is marked read-only, even when the
                    # target (/workspace) is a writable tmpfs mount. Keep the
                    # repository and temporary files on tmpfs, and run every
                    # process as the unprivileged runner with all capabilities
                    # dropped inside the disposable gVisor container.
                    read_only=False,
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                    environment={"CI": "true", "NO_COLOR": "1", "HOME": "/tmp"},
                    mem_limit=settings.sandbox_memory_limit,
                    nano_cpus=int(settings.sandbox_cpu_limit * 1_000_000_000),
                    pids_limit=settings.sandbox_pids_limit,
                    tmpfs={"/tmp": "rw,noexec,nosuid,size=512m", "/workspace": "rw,nosuid,size=1g,mode=1777"},
                    user="10001:10001",
                    detach=True,
                    labels=labels,
                    log_config=docker.types.LogConfig(type="json-file", config={"max-size": "2m", "max-file": "1"}),
                )
                container.start()
                if not container.put_archive("/workspace", workspace_archive):
                    raise SandboxIntegrationError("Repository workspace could not be transferred to the sandbox")
                if settings.sandbox_network_enabled:
                    install_network = client.networks.create(f"forgeflow-install-{task_suffix}", driver="bridge", internal=False, labels=labels)

                for name, command in commands:
                    if name.endswith("dependency install") and install_network is not None:
                        install_network.connect(container)
                    shell_command = (
                        f"/usr/bin/timeout --signal=KILL {settings.sandbox_timeout_seconds} /bin/sh -lc {shlex.quote(command)} "
                        "> /tmp/forgeflow-check.log 2>&1; code=$?; tail -c 12000 /tmp/forgeflow-check.log; exit $code"
                    )
                    try:
                        result = container.exec_run(["/bin/sh", "-lc", shell_command], workdir="/workspace", user="10001:10001", environment={"CI": "true", "NO_COLOR": "1", "HOME": "/tmp"}, demux=True)
                        stdout, stderr = result.output if isinstance(result.output, tuple) else (result.output, b"")
                        output = ((stdout or b"") + (stderr or b"")).decode("utf-8", errors="replace")[-12_000:]
                        exit_code = result.exit_code if isinstance(result.exit_code, int) else 1
                        if exit_code == 124 or exit_code == 137:
                            stalled = True
                    except Exception as error:
                        output = str(error)[:2_000]
                        exit_code = 1
                    finally:
                        if name.endswith("dependency install") and install_network is not None:
                            install_network.disconnect(container)
                    checks.append({"name": name, "command": command, "exit_code": exit_code, "output": output})
            except Exception as error:
                logger.exception("Sandbox setup failed for task %s", state.get("task_id"))
                detail = " ".join(str(error).split())[:400]
                reason = "Sandbox setup failed before checks completed"
                if detail:
                    reason = f"{reason}: {type(error).__name__}: {detail}"
                return {"workflow_status": "awaiting_integrations", "pending_integrations": ["dedicated sandbox daemon and gVisor runtime"], "pause_reason": reason}
            finally:
                if container is not None:
                    try:
                        container.remove(force=True)
                    except DockerException:
                        pass
                for network in (install_network, task_network):
                    if network is not None:
                        try:
                            network.remove()
                        except DockerException:
                            pass
                client.close()
        return {
            "checks": checks,
            "checks_passed": all(check["exit_code"] == 0 for check in checks),
            "stalled": stalled,
            "sandbox_runtime": settings.sandbox_runtime,
            "sandbox_files": checkout_files,
        }

    @staticmethod
    def _node_dependency_pause(root: Path) -> str | None:
        package_path = root / "package.json"
        if not package_path.exists() or (root / "node_modules").is_dir():
            return None
        try:
            manifest = json.loads(package_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return "The Node package manifest could not be read"
        scripts = manifest.get("scripts", {})
        if not isinstance(scripts, dict) or not any(name in scripts for name in ("test", "lint", "build")):
            return None
        if not settings.sandbox_network_enabled:
            return "Node checks need dependencies; enable SANDBOX_NETWORK_ENABLED or provide dependencies in the sandbox image"
        return None

    @staticmethod
    def _commands(root: Path) -> list[tuple[str, str]]:
        commands: list[tuple[str, str]] = []
        html_files = [path for path in root.rglob("*.html") if not {".git", "node_modules", ".venv"}.intersection(path.parts)]
        if html_files:
            html_check = (
                "python -c \"from html.parser import HTMLParser; from pathlib import Path; "
                "files=[p for p in Path('.').rglob('*.html') if not {'.git','node_modules','.venv'}.intersection(p.parts)]; "
                "assert files, 'No HTML files found'; "
                "[HTMLParser().feed(p.read_text(encoding='utf-8')) for p in files]; "
                "print('Parsed %d HTML files' % len(files))\""
            )
            commands.append(("HTML structure check", html_check))
        if any(root.rglob("*.py")):
            requirements = root / "requirements-dev.txt" if (root / "requirements-dev.txt").exists() else root / "requirements.txt"
            if settings.sandbox_network_enabled and requirements.exists():
                commands.append(("python dependency install", f"python -m pip install --no-input --disable-pip-version-check --target .forgeflow-python -r {requirements.name}"))
            elif settings.sandbox_network_enabled and (root / "pyproject.toml").exists():
                commands.append(("python dependency install", "python -m pip install --no-input --disable-pip-version-check --no-build-isolation --target .forgeflow-python ."))
            python_env = "PYTHONPATH=/workspace/.forgeflow-python${PYTHONPATH:+:$PYTHONPATH} " if settings.sandbox_network_enabled else ""
            commands.append(("python compile", f"{python_env}python -m compileall -q -x '/(node_modules|\\.forgeflow-python|\\.venv)/' ."))
            if (root / "pyproject.toml").exists() or (root / "pytest.ini").exists() or (root / "tests").is_dir():
                commands.append(("python tests", f"{python_env}pytest -q"))
            if any(root.rglob("*.py")):
                commands.append(("python security scan", f"{python_env}bandit -q -r . -x node_modules,.forgeflow-python,.venv,.git"))
        package_path = root / "package.json"
        modules_ready = (root / "node_modules").is_dir()
        if package_path.exists() and not modules_ready and settings.sandbox_network_enabled:
            if (root / "package-lock.json").exists():
                commands.append(("node dependency install", "npm ci --ignore-scripts --no-audit --no-fund && npm audit --omit=dev --audit-level=high"))
            else:
                commands.append(("node dependency install", "npm install --ignore-scripts --no-audit --no-fund && npm audit --omit=dev --audit-level=high"))
            modules_ready = True
        if package_path.exists() and modules_ready:
            try:
                scripts = json.loads(package_path.read_text(encoding="utf-8")).get("scripts", {})
            except (ValueError, OSError):
                scripts = {}
            if "test" in scripts:
                commands.append(("node tests", "npm test"))
            if "lint" in scripts:
                commands.append(("node lint", "npm run lint"))
            if "build" in scripts:
                commands.append(("node build", "npm run build"))
        return commands

    @staticmethod
    def _archive_workspace(root: Path) -> bytes:
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for path in root.rglob("*"):
                relative = path.relative_to(root)
                if ".git" in relative.parts:
                    continue
                info = tarfile.TarInfo(relative.as_posix() + ("/" if path.is_dir() else ""))
                info.uid = info.gid = 10001
                info.uname = info.gname = "runner"
                if path.is_dir():
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o777
                    archive.addfile(info)
                elif path.is_file():
                    info.size = path.stat().st_size
                    info.mode = 0o777 if path.stat().st_mode & 0o111 else 0o666
                    with path.open("rb") as content:
                        archive.addfile(info, content)
        return stream.getvalue()

    @staticmethod
    def _contains_lfs_pointers(root: Path) -> bool:
        signature = b"version https://git-lfs.github.com/spec/v1\n"
        for path in root.rglob("*"):
            try:
                if path.is_file() and path.stat().st_size < 512 and path.read_bytes().startswith(signature):
                    return True
            except OSError:
                continue
        return False
