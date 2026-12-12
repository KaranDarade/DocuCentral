import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import DashboardLayout from "@/app/(dashboard)/layout";
import { useOrgStore } from "@/lib/stores/org-store";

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
  afterEach(() => {
    vi.restoreAllMocks();
    replaceMock.mockReset();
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
});
