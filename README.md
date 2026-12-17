# ForgeFlow

ForgeFlow is an AI engineering platform that automates repository tasks by running agent workflows in isolated environments. It validates changes, performs security reviews, and drafts GitHub pull requests for human approval.

## Getting Started

ForgeFlow coordinates an engineering workflow including planning, coding, testing, and security review. 

### Prerequisites
- Docker and Docker Compose
- A GitHub App with Contents and Pull Requests read/write permissions
- An LLM API key (e.g., OpenAI, Anthropic)

### Local Installation
1. Copy the environment template: `cp .env.example .env`
2. Configure your `.env` file with `LLM_API_KEY`, `LLM_MODEL`, and GitHub App credentials.
3. Build and start the services: `docker compose up --build`
4. Access the UI at `http://localhost:3000`.

## Architecture

```text
Next.js UI (SSE progress) → server-side proxy → FastAPI (auth/validation)
                                              ├→ PostgreSQL (users/repo grants/tasks/events/checkpoints)
                                              └→ Celery + Redis → LangGraph orchestrator
                                                                   ├→ Planner / decomposer
                                                                   ├→ optional human plan approval
                                                                   ├→ Test agent → Coding agent
                                                                   ├→ Sandbox checks → Debug agent (bounded retry)
                                                                   ├→ Review agent → coding revision loop
                                                                   └→ Security agent → GitHub draft PR
```

GitHub App OAuth identifies each user. The web service syncs that user's accessible app installations and repository permissions to PostgreSQL, then signs an HttpOnly session. The API verifies a signed user identity from the web proxy and scopes task reads, updates, and events to the task owner. LangGraph persists stage events and workflow state to PostgreSQL. Failed checks route through Debug; requested review changes route back through Coding, both with bounded retries. A task can pause after planning for human approval. Exhausted or stalled runs end in `needs_help` and emit progress for the UI. The browser receives a restricted SSE event stream; the gateway token remains on the Next.js server.

## Start locally

Requirements: Docker and Docker Compose.

```sh
cp .env.example .env
# Set LLM_API_KEY, LLM_MODEL, and provider-specific token pricing in .env
docker compose up --build
```

- Web UI: http://localhost:3000
- API docs: http://localhost:8000/docs
- API health: http://localhost:8000/health
- API readiness (PostgreSQL and Redis): http://localhost:8000/ready
- PostgreSQL: `localhost:5432` (development credentials are in `compose.yaml`)
- Redis: `localhost:6379`

The API accepts either `owner/repository` or a GitHub HTTPS repository URL and normalizes it to a clone URL. It validates non-empty task descriptions, persists the initial workflow state, then queues the task with its database ID as the Celery task ID. If queue publication fails, the saved task is marked `queue_failed` and the API returns `503` with its task ID. The worker checks the signed-in user's stored GitHub App repository grant and retrieves a bounded model context.

The LangGraph Agent Manager runs Planner, Decomposer, optional plan approval, Test, Coding, sandbox checks, Review, Security, and draft PR in that order. Review requests loop back to Coding. Failed checks loop through Debug for at most three attempts. Every stage stores its state and a sanitized progress event in PostgreSQL. `GET /tasks/{task_id}/events` streams those events as SSE, including proposed file contents and draft PR metadata for the signed-in workspace UI. The worker downloads a bounded text snapshot through the GitHub API, then passes repository files and proposed patches to a gVisor-backed sandbox; the task container receives no LLM or GitHub credentials. Repository archive downloads are capped at 150 MiB and extracted checkouts at 300 MiB. Repository checkout errors pause at a dedicated resumable stage, and missing handlers pause at `awaiting_integrations` with the required configuration shown in task progress rather than claiming that agents or checks ran.

Role handlers are injected into `AgentManager` by name (`planner`, `decomposer`, `coding_agent`, `test_agent`, `sandbox_checks`, `debug_agent`, `review_agent`, `security_agent`, `draft_pull_request`). Restart the worker after changing its `.env` settings, then use `POST /tasks/{task_id}/resume` or the UI action to requeue a paused task; it resumes at the saved stage.

## Project layout

- `apps/web`: Next.js task submission UI
- `services/api`: FastAPI gateway, Celery worker, LangGraph, GitHub adapter, and sandbox control client
- `services/sandbox`: gVisor sandbox starter image
- `compose.yaml`: local development services

## Configuration

Copy `.env.example` to `.env`. Configure `LLM_API_KEY`, `LLM_MODEL`, and the selected provider's input/output price per million tokens to enable LLM handlers. The worker enforces per-task call, input-token, output-token, and cost caps. Generate long random values for `API_AUTH_TOKEN` and `WEB_SESSION_SECRET` (for example, `openssl rand -hex 32`). Compose passes each value to the services that need it. Users sign in through GitHub App OAuth and receive an HttpOnly signed session cookie. Tasks and task events are owned by the signed-in GitHub user; the API rejects access to another user's tasks.

The Planner produces a goal, plan, acceptance criteria, and risks. The Decomposer returns a dependency-checked subtask list. Test creates test changes from the specification before Coding. File changes use repository-relative paths and complete file contents. Review findings are fed into a bounded Coding revision loop; critical or high security results stop before PR creation. The GitHub adapter can read repository archives and create branches and draft PRs through GitHub's Git Data and Pull Requests APIs.

### GitHub App setup

For repository-specific access, configure a GitHub App with **Contents: read/write** and **Pull requests: read/write**. Set `GITHUB_APP_ID`, `GITHUB_APP_SLUG`, `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET`, and `GITHUB_APP_PRIVATE_KEY_BASE64` in `.env`; the private key setting is the one-line base64 encoding of the GitHub App PEM key (on macOS: `base64 -i forgeflow-app.pem | tr -d '\n'`). Set the App's OAuth callback URL to `http://localhost:3000/api/github/callback` and Setup URL to `http://localhost:3000/api/github/install`. Users sign in with GitHub, install ForgeFlow on selected repositories, and authorize the App. During sign-in ForgeFlow syncs the user's accessible repositories and write permissions to PostgreSQL. Each task is tied to that GitHub user, and the worker checks that user's repository grant before minting an installation token scoped to the repo. The App private key stays in the worker; the OAuth client secret stays in the web service. Repository tasks are rejected unless an authenticated user has connected the repository; the global PAT path has been removed.

The sandbox runner requires a **dedicated Docker daemon configured with gVisor's `runsc` runtime**. It refuses to run if the runtime is missing, applies memory/CPU/PID limits, drops Linux capabilities, disables networking for tests by default, and transfers the task into an ephemeral container tmpfs without host filesystem mounts. Do not point it at the host Docker socket or an untrusted daemon. Build the provided starter image and make it available to that daemon (for example, push it to a registry the daemon can access):

```sh
docker build -t forgeflow/sandbox:latest services/sandbox
```

Set `SANDBOX_DOCKER_HOST` to the dedicated daemon's TLS endpoint and place its `ca.pem`, `cert.pem`, and `key.pem` in `SANDBOX_DOCKER_CERTS_DIR` (mounted read-only into the worker). Public read-only checkout works without GitHub credentials; private checkout and draft PR creation require an installed GitHub App or a write-enabled fallback token. LLM and GitHub credentials are injected into the worker only and never copied into sandbox containers. `SANDBOX_NETWORK_ENABLED=true` enables network access only for dependency installation; test and scan commands still run without network.

The starter sandbox image currently supports Python compile/pytest/Bandit checks and npm scripts for repositories with a package lock. Other ecosystems need a compatible sandbox image and corresponding runner commands. This environment has no Docker or gVisor executable, so an actual isolated run and GitHub PR creation still require the configured external daemon, credentials, and repository access.

Local database credentials are for development only. Configure `DATABASE_URL` and `REDIS_URL` for other environments.

## Setup diagnostics and project checks

- **Setup check**: the UI's "Run diagnostics" button (`GET /diagnostics`) verifies service auth, LLM settings, GitHub App credentials and permissions (it authenticates to GitHub as the App), sandbox daemon/runtime/image, and the signed-in user's repository grants, with a next step for each failure.
- **HTML page check**: HTML projects are checked for parseable markup, existing local assets (scripts, stylesheets, images) and syntactically valid inline JavaScript. A separate **browser smoke test** then loads each page (up to 10) in headless Chromium, clicks visible buttons, and fails on uncaught exceptions, console errors, failed local requests, blank pages, or unexpected navigation. Rebuild the sandbox image (`services/sandbox`) to get Chromium; without it the step reports SKIPPED rather than failing. Tests needing Playwright: `pip install playwright && playwright install chromium`.
- Run the unit tests (no pytest needed): `cd services/api && python -m unittest discover -s tests` (requires the API dependencies and `node`).

## Diff review before the pull request

By default (checkbox in the task form, `require_pr_approval` in the API) a task pauses at `awaiting_pr_approval` after the security review instead of opening a PR. The UI shows a per-file unified diff, line counts, and heuristic risk flags (failed checks, medium+ security rating, deleted files, CI/Dockerfile/dependency/auth-related paths, very large changes). **Approve** (`POST /tasks/{id}/approve-pr`) opens the draft PR; **Request changes** (`POST /tasks/{id}/request-changes` with `{"feedback": "..."}`) sends the feedback to the Coding agent, re-runs checks and review, and pauses for approval again. Existing tasks without the flag keep the old behavior. Diffs are against the bounded repository snapshot; files outside it are shown as full new content.

## Task history and resume

`GET /tasks` lists the signed-in user's tasks (newest first, with status, PR link and check result; the large workflow state is not loaded). The UI's Task history panel reopens any task and replays its stage timeline from the stored event log. `POST /tasks/{id}/resume` now also works for `failed` and `queue_failed` tasks: it continues after the last completed stage rather than restarting (tasks that failed before finishing any stage restart from the planner).
