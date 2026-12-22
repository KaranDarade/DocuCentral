import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import SettingsPage from "@/app/(dashboard)/settings/page";
import { useOrgStore } from "@/lib/stores/org-store";
import {
  clearTabSession,
  isTabSessionMarked,
  markTabSessionActive,
  subscribeTabSession,
} from "@/lib/tab-session";

const replaceMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: replaceMock }),
}));

function createRelayBroadcastChannelClass(sent: Array<{ type: string }>) {
  return class RelayBroadcastChannel {
    static listeners = new Set<(e: MessageEvent) => void>();
    onmessage: ((e: MessageEvent) => void) | null = null;
    private readonly proxy: (e: MessageEvent) => void;

    constructor() {
      this.proxy = (e: MessageEvent) => this.onmessage?.(e);
      RelayBroadcastChannel.listeners.add(this.proxy);
    }
    postMessage(data: { type: string }) {
      sent.push(data);
      for (const fn of RelayBroadcastChannel.listeners) {
        fn(new MessageEvent("message", { data }));
      }
    }
    close() {
      RelayBroadcastChannel.listeners.delete(this.proxy);
    }
  };
}

describe("SettingsPage", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    replaceMock.mockReset();
    clearTabSession({ broadcast: false });
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("displays error and does not redirect when logout-all fails with 500", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/logout-all")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                error: { code: "internal_error", message: "Revocation failed." },
              }),
              { status: 500, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.includes("/api/v1/auth/sessions")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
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
              active_organization_id: null,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <SettingsPage />
      </QueryClientProvider>,
    );

    await user.click(
      screen.getByRole("button", { name: /sign out all sessions/i }),
    );
    expect(await screen.findByText(/revocation failed/i)).toBeInTheDocument();
    expect(replaceMock).not.toHaveBeenCalled();

    const currentPw = screen.getByLabelText("Current Password") as HTMLInputElement;
    const newPw = screen.getByLabelText("New Password") as HTMLInputElement;
    await user.type(currentPw, "OldSecret123!");
    await user.type(newPw, "NewSecret123!");
    const toggles = screen.getAllByRole("button", { name: /show password/i });
    expect(toggles).toHaveLength(2);
    await user.click(toggles[0]);
    await user.click(toggles[1]);
    expect(currentPw.type).toBe("text");
    expect(currentPw.value).toBe("OldSecret123!");
    expect(newPw.type).toBe("text");
    expect(newPw.value).toBe("NewSecret123!");
  });

  it("clears tab session and broadcasts logout only when revoking current session (not other sessions)", async () => {
    const user = userEvent.setup();
    markTabSessionActive();
    useOrgStore.getState().setActiveOrgId("org-1");

    const broadcasted: Array<{ type: string }> = [];
    vi.stubGlobal("BroadcastChannel", createRelayBroadcastChannelClass(broadcasted));
    const remoteLogoutSpy = vi.fn();
    const unsubscribe = subscribeTabSession(remoteLogoutSpy);

    const sessions = [
      {
        id: "sess-other",
        ip_address: "10.0.0.2",
        user_agent: "Other Browser",
        created_at: "2026-12-22T09:00:00Z",
        last_seen_at: "2026-12-22T09:30:00Z",
        is_current: false,
      },
      {
        id: "sess-current",
        ip_address: "10.0.0.1",
        user_agent: "Current Browser",
        created_at: "2026-12-22T10:00:00Z",
        last_seen_at: "2026-12-22T10:05:00Z",
        is_current: true,
      },
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.includes("/api/v1/auth/sessions/sess-other") && init?.method === "DELETE") {
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        if (url.includes("/api/v1/auth/sessions/sess-current") && init?.method === "DELETE") {
          return Promise.resolve(new Response(null, { status: 204 }));
        }
        if (url.includes("/api/v1/auth/sessions")) {
          return Promise.resolve(
            new Response(JSON.stringify(sessions), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (url.includes("/api/v1/document-types") || url.includes("status_filter=deactivated")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Acme Corp",
                slug: "acme-corp",
                role: "admin",
                created_at: "2026-11-30T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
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
              active_organization_id: "org-1",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <SettingsPage />
      </QueryClientProvider>,
    );

    const revokeButtons = await screen.findAllByRole("button", { name: /^revoke$/i });
    expect(revokeButtons).toHaveLength(2);

    // 1. Revoking a different session keeps the active tab signed in and sends no logout broadcast
    await user.click(revokeButtons[0]);
    expect(await screen.findByText("Session revoked.")).toBeInTheDocument();
    expect(isTabSessionMarked()).toBe(true);
    expect(useOrgStore.getState().activeOrgId).toBe("org-1");
    expect(broadcasted).toEqual([]);
    expect(remoteLogoutSpy).not.toHaveBeenCalled();
    expect(replaceMock).not.toHaveBeenCalled();

    // 2. Revoking the current session clears tab session, broadcasts logout, and redirects to /login
    await user.click(revokeButtons[1]);
    await waitFor(() => {
      expect(replaceMock).toHaveBeenCalledWith("/login");
    });
    expect(isTabSessionMarked()).toBe(false);
    expect(useOrgStore.getState().activeOrgId).toBeNull();
    expect(broadcasted).toContainEqual({ type: "logout" });
    expect(remoteLogoutSpy).toHaveBeenCalledTimes(1);

    unsubscribe();
  });

  it("clears tab session and broadcasts logout when signing out all sessions", async () => {
    const user = userEvent.setup();
    markTabSessionActive();
    useOrgStore.getState().setActiveOrgId("org-1");

    const broadcasted: Array<{ type: string }> = [];
    vi.stubGlobal("BroadcastChannel", createRelayBroadcastChannelClass(broadcasted));
    const remoteLogoutSpy = vi.fn();
    const unsubscribe = subscribeTabSession(remoteLogoutSpy);

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/logout-all")) {
          return Promise.resolve(
            new Response(JSON.stringify({ message: "All sessions revoked." }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (url.includes("/api/v1/auth/sessions")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (url.includes("/api/v1/document-types") || url.includes("status_filter=deactivated")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Acme Corp",
                slug: "acme-corp",
                role: "admin",
                created_at: "2026-11-30T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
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
              active_organization_id: "org-1",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={qc}>
        <SettingsPage />
      </QueryClientProvider>,
    );

    await user.click(
      screen.getByRole("button", { name: /sign out all sessions/i }),
    );
    await waitFor(() => {
      expect(replaceMock).toHaveBeenCalledWith("/login");
    });
    expect(isTabSessionMarked()).toBe(false);
    expect(useOrgStore.getState().activeOrgId).toBeNull();
    expect(broadcasted).toContainEqual({ type: "logout" });
    expect(remoteLogoutSpy).toHaveBeenCalledTimes(1);

    unsubscribe();
  });
});
