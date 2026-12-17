import { NextRequest } from "next/server";
import { z } from "zod";
import { assertSameOrigin, sessionTokens, unauthorized } from "@/lib/server-auth";
import { traceHeader, traceId, traceResponseHeaders } from "@/lib/trace";

const input = z.object({ threadId: z.string().regex(/^[A-Za-z0-9_-]{1,128}$/), orderItemId: z.number().int().positive(), orderId: z.number().int().positive(), productId: z.number().int().positive(), quantity: z.number().int().min(1).max(999), reason: z.string().min(1).max(500), agentTraceId: z.string().uuid(), reasonCategory: z.enum(["no_reason", "quality", "store_fault"]).optional(), opened: z.boolean().optional(), activated: z.boolean().optional() });

export async function POST(request: NextRequest) {
  try {
    assertSameOrigin(request, { requireOrigin: true });
    const { commerce } = await sessionTokens();
    const body = input.parse(await request.json());
    const id = traceId(request, body.agentTraceId);
    // P0-3 deterministic eligibility gate: the rule layer must allow the
    // preview before any Java action token exists. Fail closed — an
    // unreachable rule layer never falls back to an ungated preview.
    let gate: Response;
    try {
      gate = await fetch(`${process.env.AGENT_RUNTIME_URL}/api/v1/after-sales/eligibility`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${commerce}`,
          "X-Commerce-Access-Token": commerce,
          "X-BFF-Secret": process.env.BFF_TO_AGENT_SHARED_SECRET ?? "",
          "Content-Type": "application/json",
          [traceHeader]: id,
        },
        body: JSON.stringify({
          order_id: body.orderId,
          order_item_id: body.orderItemId,
          quantity: body.quantity,
          reason_category: body.reasonCategory ?? "no_reason",
          opened: body.opened ?? false,
          activated: body.activated ?? false,
        }),
        cache: "no-store",
        signal: AbortSignal.timeout(8000),
      });
    } catch {
      return Response.json({ error: "eligibility_unavailable" }, { status: 503 });
    }
    if (!gate.ok) return Response.json({ error: "eligibility_unavailable" }, { status: 503 });
    const eligibility = await gate.json().catch(() => null);
    if (!eligibility || eligibility.decision !== "allow_preview") {
      return Response.json({ error: "eligibility_denied", eligibility }, { status: 409 });
    }
    // Forward only the original Java contract fields; gate inputs stay local.
    const { reasonCategory: _category, opened: _opened, activated: _activated, ...javaBody } = body;
    const response = await fetch(`${process.env.COMMERCE_API_URL}/agent/commerce/actions/refund/preview`, { method: "POST", headers: { Authorization: `Bearer ${commerce}`, "Content-Type": "application/json", [traceHeader]: id }, body: JSON.stringify(javaBody), cache: "no-store" });
    return new Response(await response.text(), { status: response.status, headers: traceResponseHeaders(id) });
  } catch (error) {
    return error instanceof z.ZodError || error instanceof Error && error.message.includes("trace") ? Response.json({ error: "invalid_request" }, { status: 400 }) : unauthorized();
  }
}