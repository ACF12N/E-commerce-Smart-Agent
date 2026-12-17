import { adminToken, unauthorized } from "@/lib/admin-auth";

// P0-5 read-only lead panel feed. Admin session required; contact values are
// masked server-side and ciphertext is never exposed.
export async function GET() {
  try {
    const token = await adminToken();
    const response = await fetch(`${process.env.AGENT_RUNTIME_URL}/api/v1/leads`, {
      headers: { Authorization: `Bearer ${token}`, "X-BFF-Secret": process.env.BFF_TO_AGENT_SHARED_SECRET ?? "" },
      cache: "no-store",
    });
    return Response.json(await response.json(), { status: response.status });
  } catch {
    return unauthorized();
  }
}