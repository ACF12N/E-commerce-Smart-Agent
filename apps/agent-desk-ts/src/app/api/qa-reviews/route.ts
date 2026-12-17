import { NextRequest } from "next/server";
import { adminToken, unauthorized } from "@/lib/admin-auth";

// P0-4 read-only QA panel feed. Admin session required; the Agent runtime
// enforces the admin claim server-side.
export async function GET(request: NextRequest) {
  try {
    const token = await adminToken();
    const threadId = request.nextUrl.searchParams.get("thread_id");
    const query = threadId ? `?thread_id=${encodeURIComponent(threadId)}` : "";
    const response = await fetch(`${process.env.AGENT_RUNTIME_URL}/api/v1/qa-reviews${query}`, {
      headers: { Authorization: `Bearer ${token}`, "X-BFF-Secret": process.env.BFF_TO_AGENT_SHARED_SECRET ?? "" },
      cache: "no-store",
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return unauthorized();
  }
}