import { NextRequest } from "next/server";
import { gatewayFetch } from "@/lib/gateway";
import { readWebSession, sessionErrorResponse } from "@/lib/session";

export async function POST(request: NextRequest) {
  const session = readWebSession(request);
  if (!session) return sessionErrorResponse();
  const response = await gatewayFetch("/tasks", { method: "POST", body: await request.text() }, session);
  return new Response(response.body, { status: response.status, headers: { "Content-Type": "application/json" } });
}

export async function GET(request: NextRequest) {
  const session = readWebSession(request);
  if (!session) return sessionErrorResponse();
  const response = await gatewayFetch("/tasks", {}, session);
  return new Response(response.body, { status: response.status, headers: { "Content-Type": "application/json" } });
}
