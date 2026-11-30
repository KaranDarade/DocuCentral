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

export async function apiFetch<T>(
  path: string,
  options: ApiFetchOptions = {},
): Promise<T> {
  const { orgIdOverride, headers: customHeaders, ...rest } = options;
  const activeOrgId =
    orgIdOverride !== undefined
      ? orgIdOverride
      : useOrgStore.getState().activeOrgId;

  const headers = new Headers(customHeaders);
  if (!headers.has("Content-Type") && rest.body) {
    headers.set("Content-Type", "application/json");
  }
  // Required by CSRFSPAHeaderMiddleware on state-changing requests
  headers.set("X-Requested-With", "XMLHttpRequest");
  if (activeOrgId) {
    headers.set("X-Organization-Id", activeOrgId);
  }

  const res = await fetch(path, {
    ...rest,
    headers,
    credentials: "include",
  });

  if (!res.ok) {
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

  if (res.status === 204) {
    return undefined as T;
  }

  return (await res.json()) as T;
}
