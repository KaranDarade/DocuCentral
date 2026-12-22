import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AuditPage from "@/app/(dashboard)/audit/page";
import ActivityPage from "@/app/(dashboard)/activity/page";
import DashboardLayout from "@/app/(dashboard)/layout";
import { useOrgStore } from "@/lib/stores/org-store";
import { clearTabSession, markTabSessionActive } from "@/lib/tab-session";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn() }),
  usePathname: () => "/audit",
}));

function renderWithQuery(ui: React.ReactNode) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const SAMPLE_EVENTS = {
  items: [
    {
      id: "ev-1",
      organization_id: "org-1",
      actor_user_id: "u-1",
      actor_name: "Alice Historical",
      actor_email: "alice@acme.com",
      action: "document.archived",
      summary: 'Archived "contract-q4.pdf" (soft delete; history retained)',
      resource_type: "document",
      resource_id: "doc-1",
      document_id: "doc-1",
      document_filename: "contract-q4.pdf",
      document_is_archived: true,
      metadata_json: { filename: "contract-q4.pdf", title: "Q4 Contract" },
      created_at: "2026-12-10T12:00:00Z",
    },
    {
      id: "ev-2",
      organization_id: "org-1",
      actor_user_id: "u-1",
      actor_name: "Alice Historical",
      actor_email: "alice@acme.com",
      action: "document.permanently_deleted",
      summary: 'Permanently deleted "temp-scan.pdf"',
      resource_type: "document",
      resource_id: "doc-2",
      document_id: "doc-2",
      document_filename: "temp-scan.pdf",
      document_is_archived: false,
      metadata_json: { filename: "temp-scan.pdf" },
      created_at: "2026-12-10T11:30:00Z",
    },
  ],
  total: 2,
  limit: 20,
  offset: 0,
  visibility_scope: "all_organization",
};

describe("PR #2 Stage 2 Audit & Activity Pages", () => {
  beforeEach(() => {
    markTabSessionActive();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    clearTabSession({ broadcast: false });
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("shows Activity nav link for all roles while hiding Audit Log from non-admins", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u-rev",
                  email: "rev@acme.com",
                  full_name: "Reviewer User",
                  is_active: true,
                  created_at: "2026-12-01T00:00:00Z",
                },
                active_organization_id: "org-1",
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
                id: "org-1",
                name: "Acme Corp",
                slug: "acme-corp",
                created_at: "2026-12-01T00:00:00Z",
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
        <div>Body</div>
      </DashboardLayout>,
    );

    expect(await screen.findByText("Body")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /activity/i })).toHaveAttribute(
      "href",
      "/activity",
    );
    expect(screen.queryByRole("link", { name: /audit log/i })).toBeNull();
  });

  it("renders enriched /audit events, distinguishes archived vs permanently deleted, filters, and expands details", async () => {
    const user = userEvent.setup();
    useOrgStore.getState().setActiveOrgId("org-1");

    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url.includes("/api/v1/organizations/current")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "org-1",
              name: "Acme Corp",
              slug: "acme-corp",
              created_at: "2026-12-01T00:00:00Z",
              role: "admin",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/api/v1/audit/events")) {
        return Promise.resolve(
          new Response(JSON.stringify(SAMPLE_EVENTS), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      return Promise.reject(new Error(`Unexpected URL ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    renderWithQuery(<AuditPage />);

    expect(
      await screen.findByText(
        'Archived "contract-q4.pdf" (soft delete; history retained)',
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Archived")).toBeInTheDocument();
    expect(screen.getByText("Permanently Deleted")).toBeInTheDocument();
    expect(screen.getAllByText("Alice Historical").length).toBe(2);

    // Expand event details for sanitized metadata
    const detailButtons = screen.getAllByRole("button", { name: /details/i });
    await user.click(detailButtons[0]);
    expect(await screen.findByText("Sanitized Metadata")).toBeInTheDocument();
    expect(screen.getByText(/"title": "Q4 Contract"/)).toBeInTheDocument();

    // Typing search dispatches query param q=contract
    await user.type(screen.getByLabelText("Search events"), "contract");
    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(([callUrl]) =>
          String(callUrl).includes("q=contract"),
        ),
      ).toBe(true);
    });
  });

  it("blocks non-admins on /audit and renders role visibility scope on /activity including empty & error states", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Acme Corp",
                slug: "acme-corp",
                created_at: "2026-12-01T00:00:00Z",
                role: "viewer",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.includes("/api/v1/audit/activity")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                items: [],
                total: 0,
                limit: 20,
                offset: 0,
                visibility_scope: "own_only",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.reject(new Error(`Unexpected URL ${url}`));
      }),
    );

    const { unmount } = renderWithQuery(<AuditPage />);
    expect(
      await screen.findByText(/restricted to organization administrators/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Personal Activity/i }),
    ).toHaveAttribute("href", "/activity");
    unmount();

    renderWithQuery(<ActivityPage />);
    expect(
      await screen.findByText("Viewer Visibility (Own Activity Only)"),
    ).toBeInTheDocument();
    expect(
      await screen.findByText("No visible activity recorded yet."),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Filter by actor")).toBeNull();

    // Error state check when /activity API fails
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Acme Corp",
                slug: "acme-corp",
                created_at: "2026-12-01T00:00:00Z",
                role: "reviewer",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              error: { code: "internal_error", message: "Backend failed" },
            }),
            { status: 500, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    renderWithQuery(<ActivityPage />);
    expect(
      await screen.findByText(
        "Reviewer Visibility (Own + Document & Review Activity)",
      ),
    ).toBeInTheDocument();
    expect(await screen.findByText("Backend failed")).toBeInTheDocument();
  });
});
