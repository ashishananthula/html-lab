import { appUrl } from "@/lib/app-url";
import { NextRequest, NextResponse } from "next/server";

export function GET(request: NextRequest) {
  const installationId = request.nextUrl.searchParams.get("installation_id");
  if (installationId && /^\d+$/.test(installationId)) {
    // Re-authenticate so GitHub can refresh the user's installation/repository list.
    return NextResponse.redirect(appUrl("/api/github/login?refresh=1"));
  }

  const slug = process.env.GITHUB_APP_SLUG?.trim();
  if (!slug || !/^[a-z0-9-]+$/i.test(slug)) {
    return new Response("The ForgeFlow GitHub App is not configured. Set GITHUB_APP_SLUG on the web service.", {
      status: 503,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  }

  return NextResponse.redirect(`https://github.com/apps/${encodeURIComponent(slug)}/installations/new`);
}
