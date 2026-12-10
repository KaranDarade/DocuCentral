import { afterEach, describe, expect, it, vi } from "vitest";
import { POST as apiProxyPost } from "@/app/api/[...path]/route";
import { ApiError, apiFetch, apiFetchBlob } from "@/lib/api-client";
import { proxyToBackend, resolveBackendInternalUrl } from "@/lib/backend-proxy";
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

  it("apiFetchBlob sends active organization header and parses filename from Content-Disposition", async () => {
    useOrgStore.getState().setActiveOrgId("22222222-2222-2222-2222-222222222222");
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(new Uint8Array([1, 2, 3]), {
        status: 200,
        headers: {
          "Content-Type": "application/pdf",
          "Content-Disposition": 'inline; filename="quarterly-report.pdf"',
        },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const res = await apiFetchBlob("/api/v1/documents/doc-1/download?inline=true");
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = init.headers as Headers;
    expect(init.credentials).toBe("include");
    expect(headers.get("X-Organization-Id")).toBe(
      "22222222-2222-2222-2222-222222222222",
    );
    expect(headers.get("X-Requested-With")).toBe("XMLHttpRequest");
    expect(res.contentType).toBe("application/pdf");
    expect(res.filename).toBe("quarterly-report.pdf");
    expect(res.blob.size).toBe(3);
  });

  it("backend proxy reads BACKEND_INTERNAL_URL dynamically at runtime and forwards cookies/headers", async () => {
    const prevEnv = process.env.BACKEND_INTERNAL_URL;
    process.env.BACKEND_INTERNAL_URL = "http://runtime-backend.internal:9001/";
    expect(resolveBackendInternalUrl()).toBe("http://runtime-backend.internal:9001");

    const upstreamMock = vi.fn().mockResolvedValue(
      new Response("event: done\ndata: {}\n\n", {
        status: 200,
        headers: {
          "Content-Type": "text/event-stream",
          "Set-Cookie": "docucentral_session=abc; Path=/; HttpOnly",
        },
      }),
    );
    vi.stubGlobal("fetch", upstreamMock);

    const req = new Request("http://localhost:3000/api/v1/documents/1/download?inline=true", {
      method: "GET",
      headers: {
        "X-Organization-Id": "org-runtime-1",
        "X-Requested-With": "XMLHttpRequest",
      },
    });
    const proxied = await proxyToBackend(req);

    expect(upstreamMock).toHaveBeenCalledTimes(1);
    const [targetUrl, init] = upstreamMock.mock.calls[0] as [string, RequestInit];
    expect(targetUrl).toBe(
      "http://runtime-backend.internal:9001/api/v1/documents/1/download?inline=true",
    );
    expect((init.headers as Headers).get("X-Organization-Id")).toBe("org-runtime-1");
    expect(proxied.status).toBe(200);
    expect(proxied.headers.get("set-cookie")).toContain("docucentral_session=abc");
    expect(await proxied.text()).toContain("event: done");

    if (prevEnv === undefined) {
      delete process.env.BACKEND_INTERNAL_URL;
    } else {
      process.env.BACKEND_INTERNAL_URL = prevEnv;
    }
  });

  it("Next.js /api/[...path] proxy strips client-spoofed X-Forwarded-For, X-Real-IP, and Forwarded headers", async () => {
    const upstreamMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ error: { code: "invalid_credentials" } }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", upstreamMock);

    for (let i = 0; i < 3; i += 1) {
      const req = new Request("http://localhost:3000/api/v1/auth/login", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Requested-With": "XMLHttpRequest",
          "X-Forwarded-For": `203.0.113.${10 + i}`,
          "X-Real-IP": `198.51.100.${10 + i}`,
          Forwarded: `for=203.0.113.${10 + i}`,
        },
        body: JSON.stringify({ email: "user@example.com", password: "wrong" }),
      });
      const res = await apiProxyPost(req);
      expect(res.status).toBe(401);
    }

    expect(upstreamMock).toHaveBeenCalledTimes(3);
    for (const call of upstreamMock.mock.calls) {
      const [, init] = call as [string, RequestInit];
      const forwardedHeaders = init.headers as Headers;
      expect(forwardedHeaders.get("x-forwarded-for")).toBeNull();
      expect(forwardedHeaders.get("x-real-ip")).toBeNull();
      expect(forwardedHeaders.get("forwarded")).toBeNull();
      expect(forwardedHeaders.get("x-requested-with")).toBe("XMLHttpRequest");
    }
  });
});
