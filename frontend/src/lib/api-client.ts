import type { ApiErrorPayload } from "@/types/api";
import { useOrgStore } from "@/lib/stores/org-store";

export class ApiError extends Error {
  status: number;
  code: string;
  requestId?: string | null;

  constructor(
    status: number,
    code: string,
    message: string,
    requestId?: string | null,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
  }
}

export interface ApiFetchOptions extends RequestInit {
  orgIdOverride?: string | null;
}

function buildHeaders(options: ApiFetchOptions): Headers {
  const { orgIdOverride, headers: customHeaders, body } = options;
  const activeOrgId =
    orgIdOverride !== undefined
      ? orgIdOverride
      : useOrgStore.getState().activeOrgId;

  const headers = new Headers(customHeaders);
  if (
    !headers.has("Content-Type") &&
    body &&
    !(body instanceof FormData)
  ) {
    headers.set("Content-Type", "application/json");
  }
  headers.set("X-Requested-With", "XMLHttpRequest");
  if (activeOrgId) {
    headers.set("X-Organization-Id", activeOrgId);
  }
  return headers;
}

function extractFetchInit(options: ApiFetchOptions): RequestInit {
  const rest: RequestInit = { ...options };
  delete (rest as Partial<ApiFetchOptions>).orgIdOverride;
  return rest;
}

export interface BlobResponse {
  blob: Blob;
  filename: string | null;
  contentType: string | null;
}

function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const starMatch = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
  if (starMatch?.[1]) {
    try {
      return decodeURIComponent(starMatch[1].trim());
    } catch {
      return starMatch[1].trim();
    }
  }
  const plainMatch = /filename\s*=\s*"?([^";]+)"?/i.exec(header);
  return plainMatch?.[1]?.trim() ?? null;
}

async function throwIfErrorResponse(res: Response): Promise<void> {
  if (res.ok) return;
  let payload: ApiErrorPayload | null = null;
  try {
    payload = (await res.json()) as ApiErrorPayload;
  } catch {
    // ignore non-JSON error body
  }
  throw new ApiError(
    res.status,
    payload?.error?.code ?? "http_error",
    payload?.error?.message ?? `Request failed with status ${res.status}`,
    payload?.error?.request_id,
  );
}

export async function apiFetch<T>(
  path: string,
  options: ApiFetchOptions = {},
): Promise<T> {
  const rest = extractFetchInit(options);
  const headers = buildHeaders(options);

  const res = await fetch(path, {
    ...rest,
    headers,
    credentials: "include",
  });

  await throwIfErrorResponse(res);

  if (res.status === 204) {
    return undefined as T;
  }

  return (await res.json()) as T;
}

export async function apiFetchBlob(
  path: string,
  options: ApiFetchOptions = {},
): Promise<BlobResponse> {
  const rest = extractFetchInit(options);
  const headers = buildHeaders(options);

  const res = await fetch(path, {
    ...rest,
    headers,
    credentials: "include",
  });

  await throwIfErrorResponse(res);

  const blob = await res.blob();
  return {
    blob,
    filename: parseContentDispositionFilename(res.headers.get("Content-Disposition")),
    contentType: res.headers.get("Content-Type"),
  };
}

export async function apiStreamSSE(
  path: string,
  options: ApiFetchOptions,
  onEvent: (event: string, data: Record<string, unknown>) => void,
): Promise<void> {
  const rest = extractFetchInit(options);
  const headers = buildHeaders(options);

  const res = await fetch(path, {
    ...rest,
    headers,
    credentials: "include",
  });

  if (!res.ok || !res.body) {
    throw new ApiError(res.status, "stream_error", "Failed to start SSE stream.");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    const blocks = buffer.split("\n\n");
    buffer = blocks.pop() ?? "";
    for (const block of blocks) {
      let evName = "message";
      let evData = "{}";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) {
          evName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          evData = line.slice(5).trim();
        }
      }
      try {
        onEvent(evName, JSON.parse(evData) as Record<string, unknown>);
      } catch {
        // skip malformed chunk
      }
    }
  }
}
