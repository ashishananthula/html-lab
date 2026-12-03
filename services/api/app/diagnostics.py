"""Plain-language setup diagnostics for the UI."""

import base64
import time
from typing import Any

import httpx
import jwt

from app.config import settings

OK, WARN, FAIL = "ok", "warn", "fail"


def _check(id: str, label: str, status: str, message: str, action: str = "") -> dict[str, str]:
    return {"id": id, "label": label, "status": status, "message": message, "action": action}


def check_llm() -> dict[str, str]:
    missing = [name for name, ok in (
        ("LLM_API_KEY", bool(settings.llm_api_key.get_secret_value().strip())),
        ("LLM_MODEL", bool(settings.llm_model.strip())),
        ("LLM_INPUT_COST_PER_MILLION_TOKENS", settings.llm_input_cost_per_million_tokens > 0),
        ("LLM_OUTPUT_COST_PER_MILLION_TOKENS", settings.llm_output_cost_per_million_tokens > 0),
    ) if not ok]
    if missing:
        return _check("llm", "LLM provider", FAIL, "Agents cannot run; missing " + ", ".join(missing) + ".",
                      "Set these in .env and restart the api and worker containers.")
    return _check("llm", "LLM provider", OK, f"Model {settings.llm_model} is configured (cost cap ${settings.llm_max_cost_usd:g} per task).")


def check_github_app(client: httpx.Client | None = None) -> dict[str, str]:
    if not settings.github_app_id.strip() or not settings.github_app_private_key_base64.get_secret_value().strip():
        return _check("github_app", "GitHub App", FAIL, "GITHUB_APP_ID or GITHUB_APP_PRIVATE_KEY_BASE64 is not set.",
                      "Create a GitHub App and put its ID and base64-encoded private key in .env.")
    try:
        key = base64.b64decode(settings.github_app_private_key_base64.get_secret_value(), validate=True).decode("utf-8")
        now = int(time.time())
        token = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": settings.github_app_id.strip()}, key, algorithm="RS256")
    except Exception:
        return _check("github_app", "GitHub App", FAIL, "The private key is not valid base64-encoded PEM.",
                      "Re-encode it on one line: base64 -i app.pem | tr -d '\\n'")
    owns_client = client is None
    client = client or httpx.Client(base_url=settings.github_api_url.rstrip("/"), timeout=httpx.Timeout(10, connect=5))
    try:
        response = client.get("/app", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "ForgeFlow"})
    except httpx.HTTPError:
        return _check("github_app", "GitHub App", WARN, "Credentials look valid but api.github.com could not be reached.", "Check the API container's network access.")
    finally:
        if owns_client:
            client.close()
    if response.status_code == 401:
        return _check("github_app", "GitHub App", FAIL, "GitHub rejected the App credentials.", "Check that GITHUB_APP_ID matches the private key you generated.")
    if response.status_code != 200:
        return _check("github_app", "GitHub App", WARN, f"GitHub answered HTTP {response.status_code}.", "Retry in a moment.")
    permissions = response.json().get("permissions", {})
    short = [name for name, level in (("contents", "write"), ("pull_requests", "write")) if permissions.get(name) != level]
    if short:
        return _check("github_app", "GitHub App", FAIL, "The App lacks write access for: " + ", ".join(short) + ".",
                      "In the App's settings grant Contents and Pull requests read & write, then accept the update on each installation.")
    return _check("github_app", "GitHub App", OK, "Credentials are valid and the App can write contents and pull requests.")


def check_sandbox() -> dict[str, str]:
    if not settings.sandbox_docker_host.strip():
        return _check("sandbox", "Sandbox", FAIL, "SANDBOX_DOCKER_HOST is not set, so checks cannot run.",
                      "Point it at the dedicated Docker daemon that has gVisor (runsc).")
    try:
        import os

        import docker

        tls = None
        if settings.sandbox_docker_cert_path:
            d = settings.sandbox_docker_cert_path
            tls = docker.tls.TLSConfig(client_cert=(os.path.join(d, "cert.pem"), os.path.join(d, "key.pem")), ca_cert=os.path.join(d, "ca.pem"), verify=True)
        client = docker.DockerClient(base_url=settings.sandbox_docker_host, timeout=8, tls=tls)
        try:
            client.ping()
            runtimes = client.info().get("Runtimes", {})
            if settings.sandbox_runtime not in runtimes:
                return _check("sandbox", "Sandbox", FAIL, f"The daemon is reachable but has no {settings.sandbox_runtime!r} runtime.",
                              "Install gVisor on the sandbox host and register it in daemon.json.")
            try:
                client.images.get(settings.sandbox_image)
            except docker.errors.ImageNotFound:
                return _check("sandbox", "Sandbox", FAIL, f"Image {settings.sandbox_image} is missing on the sandbox daemon.",
                              "Build services/sandbox and tag it with that name on the sandbox host.")
        finally:
            client.close()
    except Exception as error:
        return _check("sandbox", "Sandbox", FAIL, f"Could not reach the Docker daemon ({type(error).__name__}).",
                      "Check SANDBOX_DOCKER_HOST, the TLS certificates in SANDBOX_DOCKER_CERT_PATH, and that the daemon is running.")
    return _check("sandbox", "Sandbox", OK, f"Daemon reachable with runtime {settings.sandbox_runtime} and image {settings.sandbox_image}.")


def check_auth() -> dict[str, str]:
    if not settings.api_auth_token.get_secret_value().strip():
        return _check("auth", "Service auth", FAIL, "API_AUTH_TOKEN is not set; signed user sessions cannot be verified.",
                      "Generate one with: openssl rand -hex 32, and set it for both web and api.")
    return _check("auth", "Service auth", OK, "API_AUTH_TOKEN is set.")


def check_repositories(grants: list[tuple[str, bool]]) -> dict[str, str]:
    if not grants:
        return _check("repositories", "Repository access", FAIL, "ForgeFlow is not installed on any repository you can access.",
                      "Install the GitHub App on the repositories you want to use, then sign in again to refresh.")
    read_only = [name for name, can_write in grants if not can_write]
    if len(read_only) == len(grants):
        return _check("repositories", "Repository access", FAIL, "Your account only has read access to the connected repositories, so PRs cannot be created.",
                      "Ask a repository admin for write access.")
    if read_only:
        return _check("repositories", "Repository access", WARN, f"{len(grants)} repositories connected; {len(read_only)} are read-only: " + ", ".join(read_only[:3]) + ("…" if len(read_only) > 3 else "."))
    return _check("repositories", "Repository access", OK, f"{len(grants)} repositories connected with write access.")


def worker_checks() -> list[dict[str, str]]:
    """Checks that need secrets only the worker holds (LLM key, App key, sandbox TLS)."""
    return [check_llm(), check_github_app(), check_sandbox()]


def worker_unavailable() -> list[dict[str, str]]:
    return [_check("worker", "Worker", FAIL, "The worker did not answer, so the LLM, GitHub App and sandbox could not be checked.",
                   "Check that the worker container is running and not busy: docker compose logs worker")]


def run_diagnostics(grants: list[tuple[str, bool]], from_worker: list[dict[str, str]]) -> dict[str, Any]:
    checks = [check_auth(), *from_worker, check_repositories(grants)]
    overall = FAIL if any(c["status"] == FAIL for c in checks) else WARN if any(c["status"] == WARN for c in checks) else OK
    return {"status": overall, "checks": checks}
