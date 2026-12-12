const HOP_BY_HOP_REQUEST_HEADERS = new Set([
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailers",
  "transfer-encoding",
  "upgrade",
  "host",
  "content-length",
  // Never forward client-supplied IP headers; Next.js cannot authenticate client IP here.
  "x-real-ip",
  "x-forwarded-for",
  "forwarded",
]);

const HOP_BY_HOP_RESPONSE_HEADERS = new Set([
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailers",
  "transfer-encoding",
  "upgrade",
  "set-cookie",
]);

export function resolveBackendInternalUrl(): string {
  const raw = process.env.BACKEND_INTERNAL_URL || "http://localhost:8000";
  return raw.replace(/\/+$/, "");
}

export async function proxyToBackend(request: Request): Promise<Response> {
  const incomingUrl = new URL(request.url);
  const targetUrl = `${resolveBackendInternalUrl()}${incomingUrl.pathname}${incomingUrl.search}`;

  const headers = new Headers();
  request.headers.forEach((value, key) => {
    if (!HOP_BY_HOP_REQUEST_HEADERS.has(key.toLowerCase())) {
      headers.set(key, value);
    }
  });
  // Keep backend payloads uncompressed so SSE and binary streams pass verbatim.
  headers.set("accept-encoding", "identity");

  const clientHost = request.headers.get("host");
  if (clientHost && !headers.has("x-forwarded-host")) {
    headers.set("x-forwarded-host", clientHost);
  }
  if (!headers.has("x-forwarded-proto")) {
    headers.set("x-forwarded-proto", incomingUrl.protocol.replace(":", ""));
  }

  const method = request.method.toUpperCase();
  const init: RequestInit & { duplex?: "half" } = {
    method,
    headers,
    redirect: "manual",
    signal: request.signal,
  };

  if (method !== "GET" && method !== "HEAD" && request.body !== null) {
    init.body = request.body;
    init.duplex = "half";
  }

  let upstream: Response;
  try {
    upstream = await fetch(targetUrl, init);
  } catch {
    return Response.json(
      {
        error: {
          code: "backend_unavailable",
          message: "Backend service is currently unavailable.",
        },
      },
      { status: 502 },
    );
  }

  const outHeaders = new Headers();
  const hasContentEncoding = upstream.headers.has("content-encoding");
  upstream.headers.forEach((value, key) => {
    const lower = key.toLowerCase();
    if (HOP_BY_HOP_RESPONSE_HEADERS.has(lower)) return;
    if (hasContentEncoding && (lower === "content-encoding" || lower === "content-length")) {
      return;
    }
    outHeaders.set(key, value);
  });

  const getSetCookie = (
    upstream.headers as Headers & { getSetCookie?: () => string[] }
  ).getSetCookie;
  if (typeof getSetCookie === "function") {
    for (const cookie of getSetCookie.call(upstream.headers)) {
      outHeaders.append("set-cookie", cookie);
    }
  } else {
    const singleCookie = upstream.headers.get("set-cookie");
    if (singleCookie) {
      outHeaders.set("set-cookie", singleCookie);
    }
  }

  return new Response(upstream.body, {
    status: upstream.status,
    statusText: upstream.statusText,
    headers: outHeaders,
  });
}
