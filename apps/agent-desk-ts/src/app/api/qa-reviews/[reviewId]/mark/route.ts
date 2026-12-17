import { NextRequest } from "next/server";
import { adminToken, assertSameOrigin, unauthorized } from "@/lib/admin-auth";

// Human verification mark only (reviewed / misjudged). No business action.
export async function POST(request: NextRequest, context: { params: Promise<{ reviewId: string }> }) {
  try {
    assertSameOrigin(request);
    const { reviewId } = await context.params;
    const id = Number(reviewId);
    if (!Number.isInteger(id) || id <= 0) return Response.json({ error: "invalid_request" }, { status: 400 });
    const body = await request.json();
    if (body?.mark !== "reviewed" && body?.mark !== "misjudged") {
      return Response.json({ error: "invalid_request" }, { status: 400 });
    }
    const token = await adminToken();
    const response = await fetch(`${process.env.AGENT_RUNTIME_URL}/api/v1/qa-reviews/${id}/mark`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "X-BFF-Secret": process.env.BFF_TO_AGENT_SHARED_SECRET ?? "",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ mark: body.mark }),
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return unauthorized();
  }
}