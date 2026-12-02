import { NextRequest, NextResponse } from "next/server";
import { clearWebSession, readWebSession } from "@/lib/session";

export async function GET(request: NextRequest) {
  const session = readWebSession(request);
  return NextResponse.json({
    authenticated: session !== null,
    github_login: session?.githubLogin ?? null,
    configured: Boolean(process.env.GITHUB_APP_ID && process.env.GITHUB_APP_CLIENT_ID && process.env.GITHUB_APP_CLIENT_SECRET && process.env.WEB_SESSION_SECRET),
  });
}

export async function DELETE() {
  const response = NextResponse.json({ authenticated: false });
  clearWebSession(response);
  return response;
}
