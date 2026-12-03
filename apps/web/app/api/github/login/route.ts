import { appUrl } from "@/lib/app-url";
import { NextRequest, NextResponse } from "next/server";
import { issueOAuthState } from "@/lib/session";

export function GET(request: NextRequest) {
  const clientId = process.env.GITHUB_APP_CLIENT_ID?.trim();
  if (!clientId || !process.env.GITHUB_APP_ID || !process.env.GITHUB_APP_CLIENT_SECRET || !process.env.WEB_SESSION_SECRET) {
    return NextResponse.json({ detail: "Configure GitHub App ID, OAuth credentials, and WEB_SESSION_SECRET first" }, { status: 503 });
  }
  const response = NextResponse.redirect("https://github.com/login/oauth/authorize");
  const state = issueOAuthState(response);
  const authorizeUrl = new URL("https://github.com/login/oauth/authorize");
  authorizeUrl.searchParams.set("client_id", clientId);
  authorizeUrl.searchParams.set("redirect_uri", appUrl("/api/github/callback").toString());
  authorizeUrl.searchParams.set("state", state);
  response.headers.set("Location", authorizeUrl.toString());
  return response;
}
