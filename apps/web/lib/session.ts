import "server-only";

import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";

const sessionCookie = "forgeflow_session";
const stateCookie = "forgeflow_oauth_state";
const sessionTtlSeconds = 12 * 60 * 60;

export type WebSession = { githubUserId: string; githubLogin: string; expiresAt: number };

function secret() {
  return process.env.WEB_SESSION_SECRET ?? "";
}

function signature(value: string) {
  return createHmac("sha256", secret()).update(value).digest("hex");
}

export function signUserId(userId: string) {
  // The API verifies this internal identity signature with the same
  // server-to-server credential used by gatewayFetch. Keep browser cookie
  // signing on WEB_SESSION_SECRET, but avoid requiring a second cross-service
  // signing secret to be synchronized independently.
  return createHmac("sha256", process.env.API_AUTH_TOKEN ?? "").update(userId).digest("hex");
}

function matchesSignature(value: string, supplied: string) {
  const expected = Buffer.from(signature(value), "hex");
  const actual = Buffer.from(supplied, "hex");
  return actual.length === expected.length && timingSafeEqual(actual, expected);
}

export function readWebSession(request: NextRequest): WebSession | null {
  const value = request.cookies.get(sessionCookie)?.value ?? "";
  const [payload, supplied] = value.split(".");
  if (!payload || !supplied || !matchesSignature(payload, supplied)) return null;
  try {
    const session = JSON.parse(Buffer.from(payload, "base64url").toString("utf8")) as WebSession;
    if (!session.githubUserId || !session.githubLogin || session.expiresAt < Math.floor(Date.now() / 1000)) return null;
    return session;
  } catch {
    return null;
  }
}

export function issueWebSession(response: NextResponse, identity: Pick<WebSession, "githubUserId" | "githubLogin">) {
  const payload = Buffer.from(JSON.stringify({ ...identity, expiresAt: Math.floor(Date.now() / 1000) + sessionTtlSeconds })).toString("base64url");
  response.cookies.set(sessionCookie, `${payload}.${signature(payload)}`, {
    httpOnly: true,
    secure: process.env.APP_ENV === "production",
    sameSite: "lax",
    path: "/",
    maxAge: sessionTtlSeconds,
  });
}

export function issueOAuthState(response: NextResponse) {
  const nonce = randomBytes(32).toString("base64url");
  const expiresAt = String(Math.floor(Date.now() / 1000) + 10 * 60);
  const value = `${nonce}.${expiresAt}.${signature(`${nonce}.${expiresAt}`)}`;
  response.cookies.set(stateCookie, value, {
    httpOnly: true,
    secure: process.env.APP_ENV === "production",
    sameSite: "lax",
    path: "/api/github",
    maxAge: 10 * 60,
  });
  return value;
}

export function validOAuthState(request: NextRequest, supplied: string) {
  const stored = request.cookies.get(stateCookie)?.value ?? "";
  if (!stored || stored !== supplied) return false;
  const [nonce, expiry, suppliedSignature] = stored.split(".");
  if (!nonce || !expiry || !suppliedSignature || !/^\d+$/.test(expiry)) return false;
  return Number(expiry) >= Math.floor(Date.now() / 1000) && matchesSignature(`${nonce}.${expiry}`, suppliedSignature);
}

export function clearWebSession(response: NextResponse) {
  response.cookies.set(sessionCookie, "", { httpOnly: true, secure: process.env.APP_ENV === "production", sameSite: "lax", path: "/", maxAge: 0 });
}

export function clearOAuthState(response: NextResponse) {
  response.cookies.set(stateCookie, "", { httpOnly: true, secure: process.env.APP_ENV === "production", sameSite: "lax", path: "/api/github", maxAge: 0 });
}

export function sessionErrorResponse() {
  if (!secret() || !process.env.GITHUB_APP_CLIENT_ID || !process.env.GITHUB_APP_CLIENT_SECRET) {
    return NextResponse.json({ detail: "GitHub sign-in is not configured" }, { status: 503 });
  }
  return NextResponse.json({ detail: "Sign in with GitHub to use ForgeFlow" }, { status: 401 });
}
