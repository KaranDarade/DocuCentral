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
  // Never forward client-supplied IP headers or dev-outbox proxy secrets.
  "x-real-ip",
  "x-forwarded-for",
  "forwarded",
  "x-dev-outbox-key",
]);

const STRICT_LOCAL_HOST_RE = /^(localhost|127\.0\.0\.1|\[::1\])(?::(\d{1,5}))?$/;

export function extractHostnameFromHostHeader(hostHeader: string | null): string | null {
  if (!hostHeader) return null;
  const trimmed = hostHeader.trim().toLowerCase();
  const match = STRICT_LOCAL_HOST_RE.exec(trimmed);
  if (!match) return null;
  const portStr = match[2];
  if (portStr !== undefined) {
    const port = Number(portStr);
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
  }
  return match[1] === "[::1]" ? "::1" : match[1];
}

export function isAllowedLocalHost(hostHeader: string | null): boolean {
  return extractHostnameFromHostHeader(hostHeader) !== null;
}

function isAllowedLocalOrigin(originHeader: string | null): boolean {
  if (originHeader === null) return true;
  try {
    const parsed = new URL(originHeader.trim());
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
    return isAllowedLocalHost(parsed.host);
  } catch {
    return false;
  }
}

function hasPathSmuggling(rawPathname: string): boolean {
  const lower = rawPathname.toLowerCase();
  if (
    lower.includes("//") ||
    lower.includes("\\") ||
    lower.includes("%2e") ||
    lower.includes("%2f") ||
    lower.includes("%5c")
  ) {
    return true;
  }
  const segments = lower.split("/");
  return segments.includes("..") || segments.includes(".");
}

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
  if (hasPathSmuggling(incomingUrl.pathname)) {
    return Response.json(
      {
        error: {
          code: "invalid_proxy_path",
          message: "Invalid request path.",
        },
      },
      { status: 400 },
    );
  }

  const normalizedPath = incomingUrl.pathname.replace(/\/+/g, "/").toLowerCase();
  const isDevOutboxRoute =
    normalizedPath === "/api/v1/dev" || normalizedPath.startsWith("/api/v1/dev/");

  if (isDevOutboxRoute) {
    const hostOk = isAllowedLocalHost(request.headers.get("host"));
    const fwdHost = request.headers.get("x-forwarded-host");
    const fwdHostOk = fwdHost === null || isAllowedLocalHost(fwdHost);
    const originOk = isAllowedLocalOrigin(request.headers.get("origin"));
    if (!hostOk || !fwdHostOk || !originOk) {
      return Response.json(
        {
          error: {
            code: "dev_outbox_forbidden",
            message: "Development outbox is only accessible from localhost.",
          },
        },
        { status: 403 },
      );
    }
  }

  const targetUrl = `${resolveBackendInternalUrl()}${incomingUrl.pathname}${incomingUrl.search}`;

  const headers = new Headers();
  request.headers.forEach((value, key) => {
    if (!HOP_BY_HOP_REQUEST_HEADERS.has(key.toLowerCase())) {
      headers.set(key, value);
    }
  });
  headers.delete("x-dev-outbox-key");
  // Keep backend payloads uncompressed so SSE and binary streams pass verbatim.
  headers.set("accept-encoding", "identity");

  if (isDevOutboxRoute) {
    const serverSecret = process.env.DEV_OUTBOX_PROXY_SECRET?.trim();
    if (serverSecret) {
      headers.set("x-dev-outbox-key", serverSecret);
    }
  }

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
