import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import DocumentsPage from "@/app/(dashboard)/documents/page";
import { apiFetch } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";

describe("Documents & FormData API client", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("omits JSON Content-Type header for FormData uploads while preserving CSRF header", async () => {
    const fetchSpy = vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ ok: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    vi.stubGlobal("fetch", fetchSpy);

    const fd = new FormData();
    fd.append("title", "Test");
    await apiFetch("/api/v1/documents", { method: "POST", body: fd });

    const [, init] = fetchSpy.mock.calls[0];
    const headers = init.headers as Headers;
    expect(headers.get("X-Requested-With")).toBe("XMLHttpRequest");
    expect(headers.has("Content-Type")).toBe(false);
  });

  it("renders uploaded document repository rows for active organization", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Org One",
                slug: "org-one",
                role: "admin",
                created_at: "2026-12-01T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              total: 1,
              items: [
                {
                  id: "doc-1",
                  organization_id: "org-1",
                  title: "Q4 Vendor Invoice",
                  original_filename: "invoice.pdf",
                  mime_type: "application/pdf",
                  size_bytes: 2048,
                  content_sha256: "abc",
                  status: "needs_review",
                  current_version: 1,
                  document_type_slug: "invoice",
                  uploaded_by_user_id: "u1",
                  tags: [],
                  metadata_json: {},
                  last_error: null,
                  created_at: "2026-12-01T00:00:00Z",
                  updated_at: "2026-12-01T00:00:00Z",
                },
              ],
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
        <DocumentsPage />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Q4 Vendor Invoice")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText("needs_review")).toBeInTheDocument();
    });
  });
});
