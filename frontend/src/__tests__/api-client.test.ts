import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, apiFetch } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";

describe("apiFetch", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("includes credentials, CSRF header, and X-Organization-Id when activeOrgId is set", async () => {
    useOrgStore.getState().setActiveOrgId("11111111-1111-1111-1111-111111111111");
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await apiFetch<{ ok: boolean }>("/api/v1/organizations/current", {
      method: "POST",
      body: JSON.stringify({ name: "Acme" }),
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.credentials).toBe("include");
    const headers = init.headers as Headers;
    expect(headers.get("X-Requested-With")).toBe("XMLHttpRequest");
    expect(headers.get("X-Organization-Id")).toBe(
      "11111111-1111-1111-1111-111111111111",
    );
  });

  it("throws structured ApiError on non-OK responses", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: {
              code: "authentication_failed",
              message: "Invalid email or password.",
              request_id: "req-123",
            },
          }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    await expect(apiFetch("/api/v1/auth/me")).rejects.toMatchObject({
      name: "ApiError",
      status: 401,
      code: "authentication_failed",
      message: "Invalid email or password.",
      requestId: "req-123",
    } satisfies Partial<ApiError>);
  });
});
