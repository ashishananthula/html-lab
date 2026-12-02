import { NextRequest } from "next/server";
import { gatewayFetch } from "@/lib/gateway";
import { readWebSession, sessionErrorResponse } from "@/lib/session";

export async function GET(request: NextRequest, { params }: { params: Promise<{ taskId: string }> }) {
  const session = readWebSession(request);
  if (!session) return sessionErrorResponse();
  const { taskId } = await params;
  const after = new URL(request.url).searchParams.get("after") ?? request.headers.get("last-event-id") ?? "0";
  const response = await gatewayFetch(`/tasks/${encodeURIComponent(taskId)}/events?after=${encodeURIComponent(after)}`, {
    headers: { Accept: "text/event-stream" },
    signal: request.signal,
  }, session);
  return new Response(response.body, { status: response.status, headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no" } });
}
