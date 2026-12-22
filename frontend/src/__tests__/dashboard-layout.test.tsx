import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import DashboardLayout from "@/app/(dashboard)/layout";
import { useOrgStore } from "@/lib/stores/org-store";
import {
  clearTabSession,
  ensureTabSessionActive,
  isTabSessionMarked,
  markTabSessionActive,
  subscribeTabSession,
} from "@/lib/tab-session";

const replaceMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: replaceMock }),
  usePathname: () => "/overview",
}));

function renderWithQuery(ui: React.ReactNode) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("DashboardLayout", () => {
  beforeEach(() => {
    markTabSessionActive();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    replaceMock.mockReset();
    clearTabSession({ broadcast: false });
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("redirects unauthenticated users (401) to /login", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({
            error: { code: "authentication_failed", message: "Auth required" },
          }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    renderWithQuery(
      <DashboardLayout>
        <div>Workspace Body</div>
      </DashboardLayout>,
    );

    await waitFor(() => {
      expect(replaceMock).toHaveBeenCalledWith("/login");
    });
  });

  it("renders organization switcher and active platform navigation when authenticated", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u1",
                  email: "priya@acme.com",
                  full_name: "Priya Sharma",
                  is_active: true,
                  created_at: "2026-11-30T00:00:00Z",
                },
                active_organization_id: "org-1",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.includes("/api/v1/notifications")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({ items: [], unread_count: 2 }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify([
              {
                id: "org-1",
                name: "Acme Corp",
                slug: "acme-corp",
                created_at: "2026-11-30T00:00:00Z",
                role: "admin",
              },
            ]),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    renderWithQuery(
      <DashboardLayout>
        <div>Workspace Body</div>
      </DashboardLayout>,
    );

    expect(await screen.findByText("Workspace Body")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByLabelText("Active Organization")).toHaveValue(
        "org-1",
      );
    });
    expect(screen.getByRole("link", { name: /documents/i })).toHaveAttribute(
      "href",
      "/documents",
    );
    expect(screen.getByRole("link", { name: /human review/i })).toHaveAttribute(
      "href",
      "/reviews",
    );
    expect(screen.getByRole("link", { name: /audit log/i })).toBeInTheDocument();
    expect(screen.getAllByTestId("docucentral-logo-mark").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("DocuCentral")).toBeInTheDocument();
  });

  it("resets stale activeOrgId when user is removed from the selected organization", async () => {
    useOrgStore.getState().setActiveOrgId("org-removed");

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u1",
                  email: "priya@acme.com",
                  full_name: "Priya Sharma",
                  is_active: true,
                  created_at: "2026-11-30T00:00:00Z",
                },
                active_organization_id: null,
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify([
              {
                id: "org-2",
                name: "Beta Corp",
                slug: "beta-corp",
                created_at: "2026-11-30T00:00:00Z",
                role: "reviewer",
              },
            ]),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    renderWithQuery(
      <DashboardLayout>
        <div>Workspace Body</div>
      </DashboardLayout>,
    );

    await waitFor(() => {
      expect(useOrgStore.getState().activeOrgId).toBe("org-2");
    });
    expect(screen.getByLabelText("Active Organization")).toHaveValue("org-2");
  });

  it("clears activeOrgId to null when no memberships remain", async () => {
    useOrgStore.getState().setActiveOrgId("org-removed");

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u1",
                  email: "priya@acme.com",
                  full_name: "Priya Sharma",
                  is_active: true,
                  created_at: "2026-11-30T00:00:00Z",
                },
                active_organization_id: null,
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(JSON.stringify([]), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }),
    );

    renderWithQuery(
      <DashboardLayout>
        <div>Workspace Body</div>
      </DashboardLayout>,
    );

    await waitFor(() => {
      expect(useOrgStore.getState().activeOrgId).toBeNull();
    });
  });

  it.each([
    { label: "HTTP 503", result: () => new Response(JSON.stringify({ error: { code: "service_unavailable", message: "DB down" } }), { status: 503, headers: { "Content-Type": "application/json" } }) },
    { label: "HTTP 500", result: () => new Response(JSON.stringify({ error: { code: "internal_error", message: "Server error" } }), { status: 500, headers: { "Content-Type": "application/json" } }) },
    { label: "network failure", result: () => Promise.reject(new TypeError("Failed to fetch")) },
  ])("preserves tab marker, cookie session, and Retry recovery on $label without calling logout", async ({ result }) => {
    useOrgStore.getState().setActiveOrgId("org-preserved");
    let failAuth = true;
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url.includes("/api/v1/auth/me")) {
        if (failAuth) {
          const out = result();
          return out instanceof Promise ? out : Promise.resolve(out);
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              user: {
                id: "u1",
                email: "priya@acme.com",
                full_name: "Priya Sharma",
                is_active: true,
                created_at: "2026-11-30T00:00:00Z",
              },
              active_organization_id: "org-preserved",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/api/v1/notifications")) {
        return Promise.resolve(
          new Response(JSON.stringify({ items: [], unread_count: 0 }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              id: "org-preserved",
              name: "Preserved Org",
              slug: "preserved-org",
              created_at: "2026-11-30T00:00:00Z",
              role: "admin",
            },
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    renderWithQuery(
      <DashboardLayout>
        <div>Workspace Body</div>
      </DashboardLayout>,
    );

    const retryBtn = await screen.findByRole("button", { name: /retry/i });
    expect(
      screen.getByText(
        "Unable to verify session. Backend may be temporarily unavailable.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /go to sign in/i })).toHaveAttribute(
      "href",
      "/login",
    );
    expect(replaceMock).not.toHaveBeenCalled();
    expect(isTabSessionMarked()).toBe(true);
    expect(useOrgStore.getState().activeOrgId).toBe("org-preserved");
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes("/api/v1/auth/logout")),
    ).toBe(false);

    // Backend recovers -> Retry succeeds cleanly without re-login
    failAuth = false;
    fireEvent.click(retryBtn);
    expect(await screen.findByText("Workspace Body")).toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();
  });

  it("revokes session and redirects to /login when BroadcastChannel confirms no other DocuCentral tabs are active", async () => {
    clearTabSession({ broadcast: false });

    class SilentBroadcastChannel {
      onmessage: ((e: MessageEvent) => void) | null = null;
      postMessage() {}
      close() {}
    }
    vi.stubGlobal("BroadcastChannel", SilentBroadcastChannel);

    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    renderWithQuery(
      <DashboardLayout>
        <div>Workspace Body</div>
      </DashboardLayout>,
    );

    await waitFor(
      () => {
        expect(replaceMock).toHaveBeenCalledWith("/login");
      },
      { timeout: 2000 },
    );
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/auth/logout",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("accepts delayed BroadcastChannel pong responses across repeated pings without false logout", async () => {
    clearTabSession({ broadcast: false });
    let pingCount = 0;

    class DelayedBroadcastChannel {
      onmessage: ((e: MessageEvent) => void) | null = null;
      postMessage(msg: { type: string; requesterId?: string }) {
        if (msg.type === "ping") {
          pingCount += 1;
          if (pingCount >= 2) {
            const targetId = msg.requesterId;
            window.setTimeout(() => {
              this.onmessage?.(
                new MessageEvent("message", {
                  data: { type: "pong", targetId },
                }),
              );
            }, 25);
          }
        }
      }
      close() {}
    }
    vi.stubGlobal("BroadcastChannel", DelayedBroadcastChannel);

    const status = await ensureTabSessionActive({
      timeoutMs: 450,
      pingIntervalMs: 80,
    });
    expect(status).toBe("active");
    expect(pingCount).toBeGreaterThanOrEqual(2);
    expect(isTabSessionMarked()).toBe(true);
  });

  it("fails safe to 'uncertain' without revoking session when BroadcastChannel or sessionStorage throws, and preserves logout broadcasts", async () => {
    clearTabSession({ broadcast: false });

    class ThrowingBroadcastChannel {
      constructor() {
        throw new DOMException("Restricted context", "SecurityError");
      }
    }
    vi.stubGlobal("BroadcastChannel", ThrowingBroadcastChannel);

    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url.includes("/api/v1/auth/me")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              user: {
                id: "u1",
                email: "priya@acme.com",
                full_name: "Priya Sharma",
                is_active: true,
                created_at: "2026-11-30T00:00:00Z",
              },
              active_organization_id: null,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify([]), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);

    renderWithQuery(
      <DashboardLayout>
        <div>Workspace Body</div>
      </DashboardLayout>,
    );

    expect(await screen.findByText("Workspace Body")).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes("/api/v1/auth/logout")),
    ).toBe(false);

    // Storage access throwing also yields 'uncertain' cleanly without crashing
    const getItemSpy = vi
      .spyOn(Storage.prototype, "getItem")
      .mockImplementation(() => {
        throw new DOMException("Blocked", "SecurityError");
      });
    expect(await ensureTabSessionActive()).toBe("uncertain");
    getItemSpy.mockRestore();

    // Logout broadcast still triggers remote tab handlers even if removeItem throws
    const delivered: Array<{ type: string }> = [];
    class RelayChannel {
      static listeners = new Set<(e: MessageEvent) => void>();
      onmessage: ((e: MessageEvent) => void) | null = null;
      constructor() {
        const proxy = (e: MessageEvent) => this.onmessage?.(e);
        RelayChannel.listeners.add(proxy);
        (this as unknown as { _proxy: (e: MessageEvent) => void })._proxy = proxy;
      }
      postMessage(data: { type: string }) {
        delivered.push(data);
        for (const fn of RelayChannel.listeners) {
          fn(new MessageEvent("message", { data }));
        }
      }
      close() {
        RelayChannel.listeners.delete(
          (this as unknown as { _proxy: (e: MessageEvent) => void })._proxy,
        );
      }
    }
    vi.stubGlobal("BroadcastChannel", RelayChannel);
    const onRemoteLogout = vi.fn();
    const unsub = subscribeTabSession(onRemoteLogout);
    const remSpy = vi
      .spyOn(Storage.prototype, "removeItem")
      .mockImplementation(() => {
        throw new DOMException("Blocked", "SecurityError");
      });
    clearTabSession();
    expect(delivered.some((m) => m.type === "logout")).toBe(true);
    expect(onRemoteLogout).toHaveBeenCalledTimes(1);
    remSpy.mockRestore();
    unsub();
  });
});
