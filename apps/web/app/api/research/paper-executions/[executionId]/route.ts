import type { NextRequest } from "next/server";

import { proxyPublicAuditRead, UUID_PATTERN } from "@/app/api/research/_read-proxy";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ executionId: string }> },
) {
  const { executionId } = await context.params;
  if (!UUID_PATTERN.test(executionId) || request.nextUrl.search) {
    return Response.json({ detail: "Audit record not found." }, { status: 404 });
  }
  return proxyPublicAuditRead(`/paper-executions/${executionId}`);
}
