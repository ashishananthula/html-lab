import { NextRequest } from "next/server";
import { gatewayFetch } from "@/lib/gateway";
import { readWebSession, sessionErrorResponse } from "@/lib/session";

export async function POST(request: NextRequest, { params }: { params: Promise<{ taskId: string }> }) {
  const session = readWebSession(request);
  if (!session) return sessionErrorResponse();
  const { taskId } = await params;
  const response = await gatewayFetch(`/tasks/${encodeURIComponent(taskId)}/request-changes`, { method: "POST", body: await request.text() }, session);
  return new Response(response.body, { status: response.status, headers: { "Content-Type": "application/json" } });
}
