import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import SettingsPage from "@/app/(dashboard)/settings/page";
import { useOrgStore } from "@/lib/stores/org-store";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn() }),
}));

function renderSettings() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <SettingsPage />
    </QueryClientProvider>,
  );
}

describe("PR #2 Stage 3 Settings Organization Lifecycle", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("requires exact name, slug, and password to deactivate, surfaces 409 draining retry, and restores", async () => {
    const user = userEvent.setup();
    useOrgStore.getState().setActiveOrgId("org-1");
    let phase: "active" | "draining" | "deactivated" = "active";

    const fetchMock = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/v1/auth/me")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              user: {
                id: "u1",
                email: "admin@acme.com",
                full_name: "Admin One",
                is_active: true,
                created_at: "2026-12-01T00:00:00Z",
              },
              active_organization_id: phase === "active" ? "org-1" : null,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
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
      if (url.includes("/api/v1/document-types")) {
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
              name: "Duplicate Name",
              slug: "dup-slug-1",
              lifecycle_status: phase,
              lifecycle_generation: 1,
              created_at: "2026-12-01T00:00:00Z",
              role: "admin",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/api/v1/organizations/deactivated")) {
        const list =
          phase === "active"
            ? []
            : [
                {
                  id: "org-1",
                  name: "Duplicate Name",
                  slug: "dup-slug-1",
                  lifecycle_status:
                    phase === "draining" ? "deactivating" : "deactivated",
                  lifecycle_generation: 2,
                  deactivation_requested_at: "2026-12-11T10:00:00Z",
                  deactivated_at:
                    phase === "deactivated" ? "2026-12-11T10:00:05Z" : null,
                  deactivation_reason: "Done",
                  active_running_jobs: 0,
                  active_execution_leases: phase === "draining" ? 1 : 0,
                  created_at: "2026-12-01T00:00:00Z",
                },
              ];
        return Promise.resolve(
          new Response(JSON.stringify(list), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        );
      }
      if (url.includes("/api/v1/organizations/org-1/deactivate") && init?.method === "POST") {
        if (phase === "active") {
          phase = "draining";
          return Promise.resolve(
            new Response(
              JSON.stringify({
                error: {
                  code: "org_deactivation_draining",
                  message: "Draining active execution leases.",
                },
              }),
              { status: 409, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        phase = "deactivated";
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "org-1",
              name: "Duplicate Name",
              slug: "dup-slug-1",
              lifecycle_status: "deactivated",
              lifecycle_generation: 2,
              deactivation_requested_at: "2026-12-11T10:00:00Z",
              deactivated_at: "2026-12-11T10:00:05Z",
              deactivation_reason: "Done",
              active_running_jobs: 0,
              active_execution_leases: 0,
              created_at: "2026-12-01T00:00:00Z",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/api/v1/organizations/org-1/lifecycle")) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "org-1",
              name: "Duplicate Name",
              slug: "dup-slug-1",
              lifecycle_status: "deactivating",
              lifecycle_generation: 2,
              deactivation_requested_at: "2026-12-11T10:00:00Z",
              deactivated_at: null,
              deactivation_reason: "Done",
              active_running_jobs: 0,
              active_execution_leases: 1,
              created_at: "2026-12-01T00:00:00Z",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      if (url.includes("/api/v1/organizations/org-1/restore") && init?.method === "POST") {
        phase = "active";
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "org-1",
              name: "Duplicate Name",
              slug: "dup-slug-1",
              lifecycle_status: "active",
              lifecycle_generation: 3,
              created_at: "2026-12-01T00:00:00Z",
              role: "admin",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.reject(new Error(`Unexpected URL ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    renderSettings();

    await waitFor(() => {
      expect(screen.getByLabelText("Organization Slug")).toHaveValue(
        "dup-slug-1",
      );
    });
    const submitBtn = screen.getByRole("button", {
      name: /deactivate organization/i,
    });
    expect(submitBtn).toBeDisabled();

    // Name only (wrong slug) keeps button disabled
    await user.type(
      screen.getByLabelText("Confirm Organization Name"),
      "Duplicate Name",
    );
    await user.type(
      screen.getByLabelText("Confirm Organization Slug"),
      "wrong-slug",
    );
    await user.type(
      screen.getByLabelText("Administrator Password"),
      "Password123!",
    );
    expect(submitBtn).toBeDisabled();

    await user.clear(screen.getByLabelText("Confirm Organization Slug"));
    await user.type(
      screen.getByLabelText("Confirm Organization Slug"),
      "dup-slug-1",
    );
    expect(submitBtn).toBeEnabled();

    // First click returns 409 draining banner with Retry Finalize Deactivation
    await user.click(submitBtn);
    expect(
      await screen.findByText(/Deactivation In Progress/i),
    ).toBeInTheDocument();

    // Retry finalizes deactivation -> 200 OK
    await user.click(
      screen.getByRole("button", { name: /retry finalize deactivation/i }),
    );
    expect(
      await screen.findByText(/has been deactivated\./i),
    ).toBeInTheDocument();

    // Restore from Deactivated Organizations card
    await user.click(
      await screen.findByRole("button", { name: /restore organization/i }),
    );
    await user.type(
      screen.getByLabelText(/Confirm Password to Restore/i),
      "Password123!",
    );
    await user.click(screen.getByRole("button", { name: /confirm restore/i }));
    await waitFor(() => {
      expect(
        screen.getByText(/restored and active\./i),
      ).toBeInTheDocument();
    });
  }, 15_000);

  it("hides Organization Danger Zone from non-admin roles", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u2",
                  email: "rev@acme.com",
                  full_name: "Reviewer",
                  is_active: true,
                  created_at: "2026-12-01T00:00:00Z",
                },
                active_organization_id: "org-1",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Acme",
                slug: "acme",
                created_at: "2026-12-01T00:00:00Z",
                role: "reviewer",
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

    renderSettings();
    await waitFor(() => {
      expect(screen.getByLabelText("Organization Slug")).toHaveValue("acme");
    });
    expect(screen.queryByText(/Organization Danger Zone/i)).toBeNull();
  });
});
