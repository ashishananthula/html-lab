"use client";

import { useCallback, useEffect, useState } from "react";
import type { FormEvent } from "react";

type Progress = {
  task_id?: string;
  status?: string;
  stage?: string;
  completed_stages?: string[];
  plan?: string[];
  acceptance_criteria?: string[];
  pending_integrations?: string[];
  require_plan_approval?: boolean;
  plan_approved?: boolean;
  checks_passed?: boolean | null;
  help_reason?: string;
  error?: string;
  pause_reason?: string;
  queue_error?: string;
  pr_url?: string;
  branch?: string;
  commit_sha?: string;
  file_changes?: Array<{
    path: string;
    operation: "create" | "update" | "delete";
    rationale?: string;
    content?: string | null;
  }>;
  llm_usage?: { calls?: number; input_tokens?: number; output_tokens?: number; estimated_cost_usd?: number };
  checks?: Array<{ name: string; command?: string; exit_code: number; output?: string }>;
  findings?: Array<{ severity: string; path?: string | null; finding: string; recommendation: string }>;
  risk_level?: string;
  change_review?: {
    summary: string;
    risks: string[];
    files: Array<{ path: string; operation: string; added: number; removed: number; diff: string; truncated: boolean; notes: string[] }>;
  } | null;
};

type DiagnosticCheck = { id: string; label: string; status: "ok" | "warn" | "fail"; message: string; action?: string };
type Diagnostics = { status: "ok" | "warn" | "fail"; checks: DiagnosticCheck[] };

type TaskSummary = { id: string; repository: string; description: string; status: string; current_stage: string; created_at: string; pr_url?: string | null; checks_passed?: boolean | null };

type ConnectedRepository = { repository: string; can_write: boolean };

const terminalStatuses = new Set(["completed", "failed", "needs_help", "awaiting_human_review", "checks_failed", "changes_requested", "security_blocked", "queue_failed"]);

export default function Home() {
  const [repository, setRepository] = useState("");
  const [description, setDescription] = useState("");
  const [requireApproval, setRequireApproval] = useState(false);
  const [requirePrApproval, setRequirePrApproval] = useState(true);
  const [feedback, setFeedback] = useState("");
  const [taskId, setTaskId] = useState("");
  const [progress, setProgress] = useState<Progress | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [githubLogin, setGithubLogin] = useState("");
  const [repositories, setRepositories] = useState<ConnectedRepository[]>([]);
  const [authConfigured, setAuthConfigured] = useState(true);
  const [history, setHistory] = useState<TaskSummary[]>([]);
  const [timeline, setTimeline] = useState<Array<{ stage: string; status: string }>>([]);
  const [diagnostics, setDiagnostics] = useState<Diagnostics | null>(null);
  const [diagnosing, setDiagnosing] = useState(false);

  useEffect(() => {
    fetch("/api/session", { cache: "no-store" })
      .then(async (response) => {
        const data = await response.json();
        setAuthenticated(response.ok && data.authenticated === true);
        setGithubLogin(data.github_login ?? "");
        setAuthConfigured(data.configured === true);
      })
      .catch(() => setAuthenticated(false));
  }, []);

  useEffect(() => {
    if (!authenticated) return;
    const savedTaskId = window.localStorage.getItem(`forgeflow:last-task-id:${githubLogin}`);
    if (savedTaskId) setTaskId(savedTaskId);
    fetch("/api/github/repositories", { cache: "no-store" })
      .then((response) => response.ok ? response.json() : [])
      .then((items) => setRepositories(Array.isArray(items) ? items : []))
      .catch(() => setRepositories([]));
  }, [authenticated, githubLogin]);

  const loadHistory = useCallback(() => {
    fetch("/api/tasks", { cache: "no-store" })
      .then((response) => response.ok ? response.json() : [])
      .then((items) => setHistory(Array.isArray(items) ? items : []))
      .catch(() => setHistory([]));
  }, []);

  useEffect(() => { if (authenticated) loadHistory(); }, [authenticated, loadHistory, taskId, progress?.status]);

  useEffect(() => {
    if (!taskId || !authenticated) return;
    setTimeline([]);
    const source = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/events`);
    source.addEventListener("progress", (event) => {
      const next = JSON.parse((event as MessageEvent).data) as Progress;
      setProgress(next);
      setTimeline((current) => {
        const item = { stage: (next as { stage?: string }).stage ?? "", status: next.status ?? "" };
        const last = current[current.length - 1];
        return last && last.stage === item.stage && last.status === item.status ? current : [...current, item];
      });
      if (next.status && terminalStatuses.has(next.status)) source.close();
    });
    source.addEventListener("close", () => source.close());
    return () => source.close();
  }, [taskId, authenticated]);

  async function runDiagnostics() {
    setDiagnosing(true);
    try {
      const response = await fetch("/api/diagnostics", { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Diagnostics failed");
      setDiagnostics(data);
    } catch (cause) {
      setDiagnostics({ status: "fail", checks: [{ id: "gateway", label: "ForgeFlow API", status: "fail", message: cause instanceof Error ? cause.message : "Could not reach the API", action: "Check that the api container is running and API_AUTH_TOKEN matches in web and api." }] });
    } finally {
      setDiagnosing(false);
    }
  }

  async function signOut() {
    await fetch("/api/session", { method: "DELETE" });
    setAuthenticated(false);
    if (githubLogin) window.localStorage.removeItem(`forgeflow:last-task-id:${githubLogin}`);
    setTaskId("");
    setProgress(null);
    setHistory([]);
    setError("");
    setGithubLogin("");
    setRepositories([]);
  }

  async function submitTask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setProgress(null);
    try {
      const response = await fetch("/api/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repository, description, require_plan_approval: requireApproval, require_pr_approval: requirePrApproval }),
      });
      const data = await response.json();
      if (!response.ok) {
        const detail = data.detail;
        throw new Error(typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map((issue: { loc?: string[]; msg?: string }) => `${issue.loc?.slice(1).join(".")}: ${issue.msg}`).join("; ") : "Task submission failed");
      }
      setTaskId(data.id);
      window.localStorage.setItem(`forgeflow:last-task-id:${githubLogin}`, data.id);
      setProgress({ task_id: data.id, status: data.status, stage: data.current_stage });
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not reach ForgeFlow");
    } finally {
      setBusy(false);
    }
  }

  async function taskAction(action: "approve-plan" | "resume" | "approve-pr" | "request-changes") {
    if (!taskId) return;
    setBusy(true);
    setError("");
    try {
      const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/${action}`, action === "request-changes"
        ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ feedback }) }
        : { method: "POST" });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail ?? `Could not ${action}`);
      setProgress((current) => ({ ...current, status: data.status, stage: data.current_stage }));
      if (action === "request-changes") setFeedback("");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : `Could not ${action}`);
    } finally {
      setBusy(false);
    }
  }

  if (authenticated === null) return <main className="shell"><p className="result">Connecting to ForgeFlow…</p></main>;

  if (!authenticated) return (
    <main className="shell">
      <header className="topbar"><a className="brand" href="#">FORGE<span>FLOW</span></a></header>
      <section className="hero"><p className="eyebrow">PERSONAL ENGINEERING WORKSPACE</p><h1>Sign in to<br /><em>ForgeFlow.</em></h1><p className="intro">Use your GitHub account. ForgeFlow only works with repositories you can access and the app is installed on.</p></section>
      <section className="workspace">{authConfigured ? <a className="github-sign-in" href="/api/github/login">CONTINUE WITH GITHUB ↗</a> : <p className="result">GitHub App OAuth credentials and WEB_SESSION_SECRET must be configured before sign-in.</p>}{error && <p className="result" role="alert">{error}</p>}</section>
      <footer><span>FORGEFLOW / PRIVATE WORKSPACE</span></footer>
    </main>
  );

  return (
    <main className="shell">
      <header className="topbar"><a className="brand" href="#">FORGE<span>FLOW</span></a><span className="status"><i /> @{githubLogin} <button className="sign-out" onClick={signOut}>SIGN OUT</button></span></header>
      <section className="hero"><p className="eyebrow">AI ENGINEERING WORKFLOW</p><h1>Ship the work.<br /><em>Keep the control.</em></h1><p className="intro">Describe a task. ForgeFlow coordinates an engineering workflow and prepares changes for your review.</p></section>
      <section className="workspace">
        <div className="section-title"><span>01</span><h2>Start a task</h2></div>
        <form onSubmit={submitTask}>
          <label htmlFor="repository">Repository</label>
          <input id="repository" list="connected-repositories" value={repository} onChange={(event) => setRepository(event.target.value)} placeholder="owner/repository or repository URL" required />
          <datalist id="connected-repositories">{repositories.map((item) => <option key={item.repository} value={item.repository.replace("https://github.com/", "")} />)}</datalist>
          <p className="github-connect">Connect a repository by <a href="/api/github/install" target="_blank" rel="noreferrer">installing ForgeFlow on GitHub ↗</a>. After installation, sign in again to refresh your repository list.</p>
          {repositories.length === 0 && <p className="github-connect">No repositories are connected yet. Install the app, then sign in again to refresh your repository list.</p>}
          <label htmlFor="description">What should ForgeFlow work on?</label>
          <textarea id="description" value={description} onChange={(event) => setDescription(event.target.value)} placeholder="Describe the change, bug, or feature…" rows={5} required />
          <label className="approval-option"><input type="checkbox" checked={requireApproval} onChange={(event) => setRequireApproval(event.target.checked)} /> Pause after planning for my approval</label>
          <label className="approval-option"><input type="checkbox" checked={requirePrApproval} onChange={(event) => setRequirePrApproval(event.target.checked)} /> Show me the diff and wait for approval before opening a pull request</label>
          <div className="form-footer"><p>Changes are prepared for human review.</p><button disabled={busy}>{busy ? "WORKING…" : "QUEUE TASK ↗"}</button></div>
        </form>
        {error && <p className="result" role="alert">{error}</p>}
      </section>
      <section className="workspace">
        <div className="section-title"><span>⚙</span><h2>Setup check</h2></div>
        <p className="github-connect">Verify the LLM, GitHub App, sandbox and your repository access.</p>
        <button type="button" disabled={diagnosing} onClick={runDiagnostics}>{diagnosing ? "CHECKING…" : "RUN DIAGNOSTICS"}</button>
        {diagnostics && <div className="changes-panel">
          {diagnostics.checks.map((check) => <article className="change-card" key={check.id}>
            <strong>{check.status === "ok" ? "✓" : check.status === "warn" ? "!" : "✗"} {check.label}</strong>
            <p>{check.message}</p>
            {check.action && check.status !== "ok" && <p className="change-rationale">Next step: {check.action}</p>}
          </article>)}
        </div>}
      </section>
      {history.length > 0 && <section className="workspace">
        <div className="section-title"><span>☰</span><h2>Task history</h2></div>
        {history.map((item) => <button type="button" key={item.id} className={`history-item${item.id === taskId ? " active" : ""}`} onClick={() => { setProgress(null); setError(""); setTaskId(item.id); window.localStorage.setItem(`forgeflow:last-task-id:${githubLogin}`, item.id); }}>
          <span><strong>{item.description.slice(0, 90)}{item.description.length > 90 ? "…" : ""}</strong><small>{item.repository.replace("https://github.com/", "")} · {new Date(item.created_at).toLocaleString()} · {item.status}{item.checks_passed === true ? " · checks passed" : item.checks_passed === false ? " · checks failed" : ""}</small></span>
          {item.pr_url && <a href={item.pr_url} target="_blank" rel="noreferrer" onClick={(event) => event.stopPropagation()}>PR ↗</a>}
        </button>)}
      </section>}
      {progress && <section className="workspace progress-panel" aria-live="polite">
        <div className="section-title"><span>02</span><h2>Live progress</h2></div>
        <p className="result">Task {taskId} · <strong>{progress.status ?? "running"}</strong> · {progress.stage ?? "queued"}</p>
        {timeline.length > 1 && <ol className="timeline">{timeline.map((item, index) => <li key={index}>{item.stage} — {item.status}</li>)}</ol>}
        {progress.completed_stages?.length ? <p>Completed: {progress.completed_stages.join(" → ")}</p> : null}
        {progress.llm_usage && <p>LLM usage: {progress.llm_usage.calls ?? 0} calls · {progress.llm_usage.input_tokens ?? 0} input tokens · estimated ${progress.llm_usage.estimated_cost_usd?.toFixed(4) ?? "0.0000"}</p>}
        {typeof progress.checks_passed === "boolean" && <p>Sandbox checks: {progress.checks_passed ? "passed" : "failed"}</p>}
        {progress.checks?.length ? <div className="changes-panel">
          <h3>Check results <span>{progress.checks.filter((check) => check.exit_code === 0).length}/{progress.checks.length} passed</span></h3>
          {progress.checks.map((check, index) => <details className="change-card" key={`${check.name}-${index}`}>
            <summary><code>{check.name}</code><span className={`change-operation ${check.exit_code === 0 ? "create" : "delete"}`}>{check.exit_code === 0 ? "passed" : `exit ${check.exit_code}`}</span></summary>
            {check.command && <p className="change-rationale">{check.command}</p>}
            {check.output && <pre className="change-content"><code>{check.output}</code></pre>}
          </details>)}
        </div> : null}
        {progress.findings?.length ? <div className="changes-panel">
          <h3>Review and security findings{progress.risk_level ? <span>risk: {progress.risk_level}</span> : null}</h3>
          {progress.findings.map((finding, index) => <article className="change-card" key={`${finding.path ?? "finding"}-${index}`}>
            <strong>{finding.severity.toUpperCase()}{finding.path ? ` · ${finding.path}` : ""}</strong>
            <p>{finding.finding}</p><p className="change-rationale">Recommendation: {finding.recommendation}</p>
          </article>)}
        </div> : null}
        {progress.plan?.length ? <><h3>Plan</h3><ol>{progress.plan.map((item, index) => <li key={`${index}-${item}`}>{item}</li>)}</ol></> : null}
        {progress.acceptance_criteria?.length ? <><h3>Acceptance criteria</h3><ul>{progress.acceptance_criteria.map((item) => <li key={item}>{item}</li>)}</ul></> : null}
        {progress.file_changes?.length ? <div className="changes-panel">
          <h3>Proposed changes <span>{progress.file_changes.length} files</span></h3>
          <p className="changes-note">Expand a file to review the complete proposed contents.</p>
          {progress.file_changes.map((change) => <details className="change-card" key={change.path}>
            <summary><code>{change.path}</code><span className={`change-operation ${change.operation}`}>{change.operation}</span></summary>
            {change.rationale && <p className="change-rationale">{change.rationale}</p>}
            {change.operation !== "delete" && typeof change.content === "string" && <pre className="change-content"><code>{change.content}</code></pre>}
          </details>)}
        </div> : null}
        {progress.change_review && <div className="changes-panel">
          <h3>Review changes before the PR <span>{progress.change_review.summary}</span></h3>
          {progress.change_review.risks.length ? <><p className="changes-note">Things to check:</p><ul className="risk-list">{progress.change_review.risks.map((risk) => <li key={risk}>{risk}</li>)}</ul></> : <p className="changes-note">No automatic risk flags. Still read the diff.</p>}
          {progress.change_review.files.map((file) => <details className="change-card" key={file.path}>
            <summary><code>{file.path}</code><span className={`change-operation ${file.operation}`}>{file.operation} +{file.added} −{file.removed}</span></summary>
            {file.notes.map((note) => <p className="change-rationale" key={note}>{note}</p>)}
            <pre className="change-content diff-content"><code>{file.diff.split("\n").map((line, index) => <span key={index} className={line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-del" : line.startsWith("@@") ? "diff-hunk" : undefined}>{line}{"\n"}</span>)}{file.truncated ? "… diff truncated; the full file is under Proposed changes" : ""}</code></pre>
          </details>)}
        </div>}
        {progress.status === "awaiting_pr_approval" && <>
          <div className="action-row"><button disabled={busy} onClick={() => taskAction("approve-pr")}>APPROVE &amp; OPEN DRAFT PR</button></div>
          <div className="revision-box">
            <label htmlFor="feedback">Or request changes</label>
            <textarea id="feedback" rows={3} value={feedback} onChange={(event) => setFeedback(event.target.value)} placeholder="Describe what should be different…" />
            <div className="action-row"><button disabled={busy || !feedback.trim()} onClick={() => taskAction("request-changes")}>REQUEST CHANGES</button></div>
          </div>
        </>}
        {progress.status === "awaiting_plan_approval" && <button disabled={busy} onClick={() => taskAction("approve-plan")}>APPROVE PLAN</button>}
        {progress.status === "awaiting_integrations" && <button disabled={busy} onClick={() => taskAction("resume")}>RESUME TASK</button>}
        {progress.status === "failed" && <button disabled={busy} onClick={() => taskAction("resume")}>RESUME TASK</button>}
        {progress.status === "queue_failed" && <button disabled={busy} onClick={() => taskAction("resume")}>RE-QUEUE TASK</button>}
        {progress.pending_integrations?.length ? <p>Waiting for: {progress.pending_integrations.join(", ")}</p> : null}
        {progress.pause_reason && <p>{progress.pause_reason}</p>}
        {progress.error && <p>{progress.error}</p>}
        {progress.queue_error && <p>{progress.queue_error}</p>}
        {progress.help_reason && <p>{progress.help_reason}</p>}
        {progress.pr_url && <div className="pull-request-card">
          <h3>Draft pull request ready</h3>
          <a href={progress.pr_url} target="_blank" rel="noreferrer">Open pull request on GitHub ↗</a>
          {progress.branch && <p>Branch: <code>{progress.branch}</code></p>}
          {progress.commit_sha && <p>Commit: <code>{progress.commit_sha.slice(0, 12)}</code></p>}
        </div>}
      </section>}
      <footer><span>FORGEFLOW / EARLY FOUNDATION</span><span>HUMAN REVIEW REQUIRED</span></footer>
    </main>
  );
}
