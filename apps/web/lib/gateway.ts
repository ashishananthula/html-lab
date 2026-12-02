import "server-only";
import { signUserId, type WebSession } from "@/lib/session";

const baseUrl = process.env.API_GATEWAY_URL ?? "http://api:8000";
const token = process.env.API_AUTH_TOKEN ?? "";

export function gatewayHeaders(json = false) {
  return {
    ...(json ? { "Content-Type": "application/json" } : {}),
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
}

export async function gatewayFetch(path: string, init: RequestInit = {}, session?: WebSession) {
  const headers = new Headers(gatewayHeaders(init.body !== undefined));
  new Headers(init.headers).forEach((value, key) => headers.set(key, value));
  if (session) {
    headers.set("X-ForgeFlow-User-ID", session.githubUserId);
    headers.set("X-ForgeFlow-User-Signature", signUserId(session.githubUserId));
  }
  return fetch(new URL(path, baseUrl), {
    ...init,
    headers,
    cache: "no-store",
  });
}
