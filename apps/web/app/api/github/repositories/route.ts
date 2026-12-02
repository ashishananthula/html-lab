import { NextRequest, NextResponse } from "next/server";
import { gatewayFetch } from "@/lib/gateway";
import { readWebSession, sessionErrorResponse } from "@/lib/session";

export async function GET(request: NextRequest) {
  const session = readWebSession(request);
  if (!session) return sessionErrorResponse();
  const response = await gatewayFetch("/github/repositories", {}, session);
  return new NextResponse(response.body, { status: response.status, headers: { "Content-Type": "application/json" } });
}
