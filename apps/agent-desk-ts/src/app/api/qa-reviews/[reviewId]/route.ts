import { NextRequest } from "next/server";
import { adminToken, unauthorized } from "@/lib/admin-auth";

export async function GET(_request: NextRequest, context: { params: Promise<{ reviewId: string }> }) {
  try {
    const { reviewId } = await context.params;
    const id = Number(reviewId);
    if (!Number.isInteger(id) || id <= 0) return Response.json({ error: "invalid_request" }, { status: 400 });
    const token = await adminToken();
    const response = await fetch(`${process.env.AGENT_RUNTIME_URL}/api/v1/qa-reviews/${id}`, {
      headers: { Authorization: `Bearer ${token}`, "X-BFF-Secret": process.env.BFF_TO_AGENT_SHARED_SECRET ?? "" },
      cache: "no-store",
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return unauthorized();
  }
}