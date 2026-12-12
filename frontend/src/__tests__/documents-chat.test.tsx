import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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

  it("resets file input, filename state, and optional title after a successful document upload", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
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
        if (url.includes("/api/v1/documents") && init?.method === "POST") {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "doc-uploaded",
                organization_id: "org-1",
                title: "Q4 Hosting Invoice",
                original_filename: "inv.txt",
                mime_type: "text/plain",
                size_bytes: 12,
                content_sha256: "abc",
                status: "uploaded",
                current_version: 1,
                document_type_slug: null,
                uploaded_by_user_id: "u1",
                tags: [],
                metadata_json: {},
                last_error: null,
                created_at: "2026-12-01T00:00:00Z",
                updated_at: "2026-12-01T00:00:00Z",
              }),
              { status: 201, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(JSON.stringify({ total: 0, items: [] }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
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

    const fileInput = (await screen.findByLabelText(
      /document file/i,
    )) as HTMLInputElement;
    const titleInput = screen.getByLabelText(
      /title \(optional\)/i,
    ) as HTMLInputElement;
    const submitBtn = screen.getByRole("button", { name: /upload document/i });
    expect(submitBtn).toBeDisabled();

    const user = userEvent.setup();
    const sampleFile = new File(["invoice content"], "inv.txt", {
      type: "text/plain",
    });
    await user.upload(fileInput, sampleFile);
    await user.type(titleInput, "Q4 Hosting Invoice");

    expect(titleInput.value).toBe("Q4 Hosting Invoice");
    expect(fileInput.files?.[0]?.name).toBe("inv.txt");
    expect(submitBtn).toBeEnabled();

    fireEvent.submit(submitBtn.closest("form")!);

    expect(
      await screen.findByText(/uploaded "Q4 Hosting Invoice"/i),
    ).toBeInTheDocument();
    await waitFor(() => {
      expect(titleInput.value).toBe("");
      expect(fileInput.value).toBe("");
      expect(submitBtn).toBeDisabled();
    });
  });

  it("preserves selected file and title when document upload fails", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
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
        if (url.includes("/api/v1/documents") && init?.method === "POST") {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                error: {
                  code: "validation_error",
                  message: "Unsupported file format.",
                },
              }),
              { status: 400, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(JSON.stringify({ total: 0, items: [] }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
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

    const fileInput = (await screen.findByLabelText(
      /document file/i,
    )) as HTMLInputElement;
    const titleInput = screen.getByLabelText(
      /title \(optional\)/i,
    ) as HTMLInputElement;
    const submitBtn = screen.getByRole("button", { name: /upload document/i });

    const user = userEvent.setup();
    const badFile = new File(["bad"], "bad.bin", {
      type: "application/octet-stream",
    });
    await user.upload(fileInput, badFile);
    await user.type(titleInput, "Keep My Title");
    fireEvent.submit(submitBtn.closest("form")!);

    expect(
      await screen.findByText(/unsupported file format/i),
    ).toBeInTheDocument();
    expect(titleInput.value).toBe("Keep My Title");
    expect(fileInput.files?.[0]?.name).toBe("bad.bin");
    expect(submitBtn).toBeEnabled();
  });
});
