import { appUrl } from "@/lib/app-url";
import { NextRequest, NextResponse } from "next/server";
import { clearOAuthState, issueWebSession, validOAuthState } from "@/lib/session";
import { gatewayFetch } from "@/lib/gateway";

type GitHubInstallation = { id?: number; app_id?: number };
type GitHubRepository = { full_name?: string; permissions?: Record<string, boolean> };

async function githubJson(url: string, token: string) {
  const response = await fetch(url, {
    headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${token}`, "X-GitHub-Api-Version": "2022-11-28" },
    cache: "no-store",
  });
  if (!response.ok) throw new Error("GitHub account or installation access could not be verified");
  return response.json();
}

async function fetchPages<T>(firstUrl: string, token: string): Promise<T[]> {
  const all: T[] = [];
  let nextUrl: string | null = firstUrl;
  for (let page = 0; nextUrl && page < 50; page += 1) {
    const url: URL = new URL(nextUrl);
    if (url.protocol !== "https:" || url.hostname !== "api.github.com") throw new Error("Unexpected GitHub pagination URL");
    const response: Response = await fetch(url, {
      headers: { Accept: "application/vnd.github+json", Authorization: `Bearer ${token}`, "X-GitHub-Api-Version": "2022-11-28" },
      cache: "no-store",
    });
    if (!response.ok) throw new Error("GitHub repository access could not be listed");
    const payload = await response.json() as { installations?: T[]; repositories?: T[] };
    all.push(...(payload.installations ?? payload.repositories ?? []));
    const link: string = response.headers.get("link") ?? "";
    const next: string | undefined = link.split(",").find((part: string) => part.includes('rel="next"'));
    nextUrl = next?.match(/<([^>]+)>/)?.[1] ?? null;
  }
  if (nextUrl) throw new Error("GitHub returned too many repository pages to sync safely");
  return all;
}

export async function GET(request: NextRequest) {
  const state = request.nextUrl.searchParams.get("state") ?? "";
  const code = request.nextUrl.searchParams.get("code") ?? "";
  if (!validOAuthState(request, state)) {
    return NextResponse.json({ detail: "GitHub sign-in state expired or did not match; try again" }, { status: 400 });
  }
  if (!code || request.nextUrl.searchParams.has("error")) {
    return NextResponse.json({ detail: "GitHub sign-in was cancelled or denied" }, { status: 400 });
  }

  const clientId = process.env.GITHUB_APP_CLIENT_ID ?? "";
  const clientSecret = process.env.GITHUB_APP_CLIENT_SECRET ?? "";
  const appId = Number(process.env.GITHUB_APP_ID ?? "");
  if (!clientId || !clientSecret || !Number.isSafeInteger(appId) || appId <= 0) {
    return NextResponse.json({ detail: "GitHub App sign-in is not fully configured" }, { status: 503 });
  }

  try {
    const tokenResponse = await fetch("https://github.com/login/oauth/access_token", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify({ client_id: clientId, client_secret: clientSecret, code }),
      cache: "no-store",
    });
    const tokenPayload = await tokenResponse.json() as { access_token?: string; error?: string };
    if (!tokenResponse.ok || !tokenPayload.access_token) throw new Error("GitHub did not authorize ForgeFlow");
    const accessToken = tokenPayload.access_token;
    const user = await githubJson("https://api.github.com/user", accessToken) as { id?: number; login?: string };
    if (!Number.isSafeInteger(user.id) || !user.login) throw new Error("GitHub did not return a valid account identity");

    const installations = await fetchPages<GitHubInstallation>("https://api.github.com/user/installations?per_page=100", accessToken);
    const appInstallations = installations.filter((item) => item.app_id === appId && Number.isSafeInteger(item.id));
    const repositoryAccess: Array<{ repository: string; installation_id: number; can_write: boolean }> = [];
    for (const installation of appInstallations) {
      const repositories = await fetchPages<GitHubRepository>(`https://api.github.com/user/installations/${installation.id}/repositories?per_page=100`, accessToken);
      for (const repository of repositories) {
        if (!repository.full_name || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repository.full_name)) continue;
        const permissions = repository.permissions ?? {};
        repositoryAccess.push({
          repository: `https://github.com/${repository.full_name}`,
          installation_id: installation.id!,
          can_write: permissions.push === true || permissions.maintain === true || permissions.admin === true,
        });
      }
    }

    const syncResponse = await gatewayFetch("/github/connections/sync", {
      method: "POST",
      body: JSON.stringify({ github_user_id: String(user.id), github_login: user.login, repositories: repositoryAccess }),
    });
    if (!syncResponse.ok) throw new Error("ForgeFlow could not save your GitHub repository access; check API_AUTH_TOKEN");

    const response = NextResponse.redirect(appUrl("/"));
    issueWebSession(response, { githubUserId: String(user.id), githubLogin: user.login });
    clearOAuthState(response);
    return response;
  } catch (error) {
    const response = NextResponse.json({ detail: error instanceof Error ? error.message : "GitHub sign-in failed" }, { status: 502 });
    clearOAuthState(response);
    return response;
  }
}
