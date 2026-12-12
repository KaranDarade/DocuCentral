import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import DevOutboxPage from "@/app/dev/outbox/page";
import { isAllowedLocalHost, proxyToBackend } from "@/lib/backend-proxy";

function renderOutbox() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <DevOutboxPage />
    </QueryClientProvider>,
  );
}

describe("PR #2 Stage 4 Dev Outbox Proxy Security & UI", () => {
  const origSecret = process.env.DEV_OUTBOX_PROXY_SECRET;

  afterEach(() => {
    vi.restoreAllMocks();
    if (origSecret === undefined) {
      delete process.env.DEV_OUTBOX_PROXY_SECRET;
    } else {
      process.env.DEV_OUTBOX_PROXY_SECRET = origSecret;
    }
  });

  it("enforces localhost Host check, strips spoofed key, and attaches server secret on Next.js proxy", async () => {
    expect(isAllowedLocalHost("localhost:3000")).toBe(true);
    expect(isAllowedLocalHost("127.0.0.1:3000")).toBe(true);
    expect(isAllowedLocalHost("[::1]:3000")).toBe(true);
    expect(isAllowedLocalHost("evil.example.com")).toBe(false);
    expect(isAllowedLocalHost("192.168.1.50:3000")).toBe(false);
    expect(isAllowedLocalHost("localhost:3000, evil.com")).toBe(false);
    expect(isAllowedLocalHost("[::1]evil")).toBe(false);
    expect(isAllowedLocalHost("localhost@evil.com")).toBe(false);
    expect(isAllowedLocalHost("localhost:99999")).toBe(false);

    process.env.DEV_OUTBOX_PROXY_SECRET = "server-only-outbox-secret";
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ items: [], total: 0, max_capacity: 200 }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    // 1. Remote Host rejected locally with 403 before calling upstream fetch
    const remoteReq = new Request("http://evil.example.com/api/v1/dev/outbox", {
      headers: {
        host: "evil.example.com",
        "x-dev-outbox-key": "client-spoof",
      },
    });
    const remoteRes = await proxyToBackend(remoteReq);
    expect(remoteRes.status).toBe(403);
    expect(fetchMock).not.toHaveBeenCalled();

    // 2. External x-forwarded-host or external origin also rejected with 403
    const spoofFwdHostReq = new Request("http://localhost:3000/api/v1/dev/outbox", {
      headers: {
        host: "localhost:3000",
        "x-forwarded-host": "attacker.example.com",
      },
    });
    expect((await proxyToBackend(spoofFwdHostReq)).status).toBe(403);

    const extOriginReq = new Request("http://localhost:3000/api/v1/dev/outbox", {
      headers: {
        host: "localhost:3000",
        origin: "https://evil.example.com",
      },
    });
    expect((await proxyToBackend(extOriginReq)).status).toBe(403);

    // 3. Path smuggling (double-slash, %2e%2e, %2f) cannot bypass Host/secret gate
    for (const smuggledUrl of [
      "http://evil.com//api/v1/dev/outbox",
      "http://evil.com/api/v1/health/%2e%2e/dev/outbox",
      "http://evil.com/api/v1/dev%2foutbox",
    ]) {
      const res = await proxyToBackend(
        new Request(smuggledUrl, { headers: { host: "evil.com" } }),
      );
      expect(res.status).toBeGreaterThanOrEqual(400);
      expect(res.status).toBeLessThan(500);
    }
    expect(fetchMock).not.toHaveBeenCalled();

    // 3. Valid localhost request overwrites client-supplied key with server DEV_OUTBOX_PROXY_SECRET
    const localReq = new Request("http://localhost:3000/api/v1/dev/outbox", {
      headers: {
        host: "localhost:3000",
        "x-dev-outbox-key": "attacker-forged-key",
      },
    });
    const localRes = await proxyToBackend(localReq);
    expect(localRes.status).toBe(200);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const forwardedHeaders = init.headers as Headers;
    expect(forwardedHeaders.get("x-dev-outbox-key")).toBe(
      "server-only-outbox-secret",
    );
  });

  it("renders empty state when no emails are captured", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ items: [], total: 0, max_capacity: 200 }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );

    renderOutbox();
    await waitFor(() =>
      expect(screen.getByText(/no captured emails in memory yet/i)).toBeInTheDocument(),
    );
    expect(screen.getByText(/development only · memory-only/i)).toBeInTheDocument();
  });

  it("renders captured email list, HTML/Plain Text toggle, and clears outbox", async () => {
    const user = userEvent.setup();
    let messages = [
      {
        id: "msg-1",
        kind: "password_reset",
        to: "alice@acme.com",
        subject: "Reset your DocuCentral password",
        action_url: "http://localhost:3000/reset-password?token=tok123",
        created_at: "2026-12-12T09:00:00Z",
        body: "Reset link: http://localhost:3000/reset-password?token=tok123",
        html_body: "<html><body><p>HTML Reset Preview Body</p></body></html>",
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.endsWith("/api/v1/dev/outbox") && init?.method === "DELETE") {
          const cleared = messages.length;
          messages = [];
          return Promise.resolve(
            new Response(
              JSON.stringify({ cleared, message: "Development email outbox cleared." }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.endsWith("/api/v1/dev/outbox/msg-1")) {
          return Promise.resolve(
            new Response(JSON.stringify(messages[0]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (url.endsWith("/api/v1/dev/outbox")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                items: messages,
                total: messages.length,
                max_capacity: 200,
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(new Response("{}", { status: 404 }));
      }),
    );

    renderOutbox();
    await waitFor(() =>
      expect(screen.getByText("To: alice@acme.com")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTitle("Email HTML preview")).toHaveAttribute(
        "sandbox",
        "",
      ),
    );

    await user.click(screen.getByRole("button", { name: /plain text/i }));
    expect(
      screen.getByText(/Reset link: http:\/\/localhost:3000\/reset-password\?token=tok123/i),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /clear outbox/i }));
    await waitFor(() =>
      expect(screen.getByText(/cleared 1 captured email/i)).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByText(/no captured emails in memory yet/i)).toBeInTheDocument(),
    );
  });

  it("blocks protocol-relative, javascript:, and off-origin action URLs", async () => {
    for (const badUrl of [
      "//evil.example.com/phish",
      "/\\evil.example.com/phish",
      "javascript:alert(1)",
      "https://evil.example.com/phish",
    ]) {
      vi.stubGlobal(
        "fetch",
        vi.fn().mockImplementation((url: string) => {
          if (url.endsWith("/api/v1/dev/outbox")) {
            return Promise.resolve(
              new Response(
                JSON.stringify({
                  items: [
                    {
                      id: "bad-url-1",
                      kind: "password_reset",
                      to: "alice@acme.com",
                      subject: "Malicious Link Check",
                      action_url: badUrl,
                      created_at: "2026-12-12T09:00:00Z",
                    },
                  ],
                  total: 1,
                  max_capacity: 200,
                }),
                { status: 200, headers: { "Content-Type": "application/json" } },
              ),
            );
          }
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "bad-url-1",
                kind: "password_reset",
                to: "alice@acme.com",
                subject: "Malicious Link Check",
                action_url: badUrl,
                created_at: "2026-12-12T09:00:00Z",
                body: "Body text",
                html_body: null,
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }),
      );

      const { unmount } = renderOutbox();
      await waitFor(() =>
        expect(screen.getByText("Malicious Link Check")).toBeInTheDocument(),
      );
      expect(screen.queryByRole("link", { name: /open action link/i })).toBeNull();
      unmount();
    }
  });
});
