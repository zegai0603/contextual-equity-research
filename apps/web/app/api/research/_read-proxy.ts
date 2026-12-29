import "server-only";

const READ_TIMEOUT_MS = Number(process.env.API_READ_TIMEOUT_MS ?? 8_000);

export const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

export async function proxyPublicAuditRead(path: string) {
  const base = (process.env.API_INTERNAL_URL ?? "http://127.0.0.1:8000").replace(/\/$/, "");
  let response: Response;
  try {
    response = await fetch(`${base}${path}`, {
      cache: "no-store",
      signal: AbortSignal.timeout(READ_TIMEOUT_MS),
    });
  } catch (error) {
    const name = error instanceof Error ? error.name : "";
    const timedOut = name === "AbortError" || name === "TimeoutError";
    return Response.json(
      { detail: timedOut ? "Audit record request timed out." : "Audit record is unavailable." },
      { status: timedOut ? 504 : 502 },
    );
  }

  if (!response.ok) {
    return Response.json(
      { detail: response.status === 404 ? "Audit record not found." : "Audit record is unavailable." },
      { status: response.status === 404 ? 404 : 502 },
    );
  }

  const headers = new Headers({
    "content-type": response.headers.get("content-type") ?? "application/json",
    "cache-control": "no-store",
  });
  const disposition = response.headers.get("content-disposition");
  if (disposition) headers.set("content-disposition", disposition);
  return new Response(response.body, { status: 200, headers });
}
