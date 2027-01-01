import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import DashboardLayout from "@/app/(dashboard)/layout";
import OverviewPage from "@/app/(dashboard)/overview/page";
import DocumentsPage from "@/app/(dashboard)/documents/page";
import DocumentDetailPage from "@/app/(dashboard)/documents/[id]/page";
import ReviewsPage from "@/app/(dashboard)/reviews/page";
import ChatPage from "@/app/(dashboard)/chat/page";
import ReviewWorkspacePage from "@/app/(dashboard)/reviews/[id]/page";
import TeamPage from "@/app/(dashboard)/team/page";
import WorkflowsPage from "@/app/(dashboard)/workflows/page";
import SettingsPage from "@/app/(dashboard)/settings/page";
import { DocumentFilePreview } from "@/components/documents/document-file-preview";
import { useOrgStore } from "@/lib/stores/org-store";
import { clearTabSession, markTabSessionActive } from "@/lib/tab-session";

const replaceMock = vi.fn();
const pushMock = vi.fn();
const routerMock = { replace: replaceMock, push: pushMock };
const paramsMock = { id: "doc-1" };

vi.mock("next/navigation", () => ({
  useRouter: () => routerMock,
  usePathname: () => "/overview",
  useParams: () => paramsMock,
}));

function renderWithQuery(ui: React.ReactNode) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("QA Stabilization & A11y Regressions", () => {
  beforeEach(() => {
    markTabSessionActive();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    replaceMock.mockReset();
    clearTabSession({ broadcast: false });
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("QA-06: holds children behind initializing state until orgsQuery resolves and sets activeOrgId", async () => {
    let resolveOrgs!: (res: Response) => void;
    const pendingOrgs = new Promise<Response>((resolve) => {
      resolveOrgs = resolve;
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u1",
                  email: "admin@acme.com",
                  full_name: "Admin",
                  is_active: true,
                  created_at: "2026-12-01T00:00:00Z",
                },
                active_organization_id: null,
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
        return pendingOrgs;
      }),
    );

    renderWithQuery(
      <DashboardLayout>
        <div>Loaded Workspace Body</div>
      </DashboardLayout>,
    );

    expect(
      screen.getByText("Loading workspace..."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Loaded Workspace Body")).not.toBeInTheDocument();

    resolveOrgs(
      new Response(
        JSON.stringify([
          {
            id: "org-hydrated",
            name: "Hydrated Org",
            slug: "hydrated-org",
            role: "admin",
            created_at: "2026-12-01T00:00:00Z",
          },
        ]),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    expect(await screen.findByText("Loaded Workspace Body")).toBeInTheDocument();
    expect(useOrgStore.getState().activeOrgId).toBe("org-hydrated");
  });

  it("QA-07 & QA-10: hides upload for viewer role and clears file input only on successful upload", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Org",
                slug: "org",
                role: "viewer",
                created_at: "2026-12-01T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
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

    const viewerRender = renderWithQuery(<DocumentsPage />);
    expect(
      await screen.findByText("No matching documents found."),
    ).toBeInTheDocument();
    expect(screen.queryByText("Upload Document")).not.toBeInTheDocument();
    viewerRender.unmount();

    // Re-render as admin to test file input clear on success
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Org",
                slug: "org",
                role: "admin",
                created_at: "2026-12-01T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (init?.method === "POST") {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "doc-new",
                organization_id: "org-1",
                title: "Custom Title",
                original_filename: "sample.pdf",
                mime_type: "application/pdf",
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

    renderWithQuery(<DocumentsPage />);
    const fileInput = (await screen.findByLabelText("Document File")) as HTMLInputElement;
    const titleInput = screen.getByLabelText("Title (optional)") as HTMLInputElement;
    const file = new File(["pdf-bytes"], "sample.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [file] } });
    fireEvent.change(titleInput, { target: { value: "Custom Title" } });
    fireEvent.submit(fileInput.closest("form")!);

    expect(await screen.findByText(/Uploaded "Custom Title"/)).toBeInTheDocument();
    expect(titleInput.value).toBe("");
    expect(fileInput.value).toBe("");
  });

  it("QA-07: DocumentDetailPage opens accessible archive dialog without window.confirm and deletes on confirmation", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    let deleted = false;
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Org",
                slug: "org",
                role: "admin",
                created_at: "2026-12-01T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (init?.method === "DELETE") {
          deleted = true;
          return Promise.resolve(
            new Response(JSON.stringify({ message: "Document archived." }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (url.endsWith("/content")) {
          return Promise.resolve(
            new Response(new Blob(["hello"], { type: "text/plain" }), {
              status: 200,
              headers: { "Content-Type": "text/plain" },
            }),
          );
        }
        if (url.endsWith("/extraction")) {
          return Promise.resolve(
            new Response(JSON.stringify({ error: { message: "None" } }), {
              status: 404,
            }),
          );
        }
        if (url.endsWith("/api/v1/documents/doc-1")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                document: {
                  id: "doc-1",
                  organization_id: "org-1",
                  title: "Important Invoice",
                  original_filename: "inv.txt",
                  mime_type: "text/plain",
                  size_bytes: 5,
                  content_sha256: "abc",
                  status: "ready",
                  current_version: 1,
                  document_type_slug: "invoice",
                  uploaded_by_user_id: "u1",
                  tags: [],
                  metadata_json: {},
                  last_error: null,
                  created_at: "2026-12-01T00:00:00Z",
                  updated_at: "2026-12-01T00:00:00Z",
                },
                versions: [],
                pages: [],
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

    renderWithQuery(<DocumentDetailPage />);
    const archiveBtn = await screen.findByRole("button", { name: "Archive" });
    fireEvent.click(archiveBtn);

    const dialog = await screen.findByRole("dialog", { name: "Archive Document?" });
    expect(dialog).toBeInTheDocument();

    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(deleted).toBe(false);

    fireEvent.click(archiveBtn);
    fireEvent.click(
      await screen.findByRole("button", { name: "Confirm Archive" }),
    );
    await waitFor(() => {
      expect(deleted).toBe(true);
    });
  });

  it("QA-02: DocumentFilePreview creates and revokes Blob Object URL cleanly on unmount", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createSpy = vi
      .fn()
      .mockReturnValue("blob:http://localhost:3000/test-pdf");
    const revokeSpy = vi.fn();
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      writable: true,
      value: createSpy,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      writable: true,
      value: revokeSpy,
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(() =>
        Promise.resolve(
          new Response(new Blob(["%PDF-1.4"], { type: "application/pdf" }), {
            status: 200,
            headers: { "Content-Type": "application/pdf" },
          }),
        ),
      ),
    );

    const { unmount } = renderWithQuery(
      <DocumentFilePreview
        documentId="doc-pdf"
        title="Sample PDF Preview"
        originalFilename="sample.pdf"
        mimeType="application/pdf"
      />,
    );

    const iframe = await screen.findByTitle("Sample PDF Preview");
    expect(iframe).toHaveAttribute("src", "blob:http://localhost:3000/test-pdf");
    expect(createSpy).toHaveBeenCalledTimes(1);

    unmount();
    expect(revokeSpy).toHaveBeenCalledWith(
      "blob:http://localhost:3000/test-pdf",
    );

    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      writable: true,
      value: origCreate,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      writable: true,
      value: origRevoke,
    });
  });

  it("DocumentFilePreview shows Open PDF fallback instead of iframe when navigator.pdfViewerEnabled is false", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    const origPdfViewerDesc = Object.getOwnPropertyDescriptor(
      navigator,
      "pdfViewerEnabled",
    );
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createSpy = vi
      .fn()
      .mockReturnValue("blob:http://localhost:3000/download-pdf");
    const revokeSpy = vi.fn();
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    Object.defineProperty(navigator, "pdfViewerEnabled", {
      configurable: true,
      value: false,
    });
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      writable: true,
      value: createSpy,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      writable: true,
      value: revokeSpy,
    });

    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        new Response(new Blob(["%PDF-1.4"], { type: "application/pdf" }), {
          status: 200,
          headers: {
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="invoice.pdf"',
          },
        }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    try {
      const { unmount } = renderWithQuery(
        <DocumentFilePreview
          documentId="doc-pdf"
          title="Mobile PDF Preview"
          originalFilename="invoice.pdf"
          mimeType="application/pdf"
        />,
      );

      const openButton = await screen.findByRole("button", {
        name: "Open PDF",
      });
      expect(screen.getByRole("alert")).toHaveTextContent(
        /inline pdf preview/i,
      );
      expect(screen.queryByTitle("Mobile PDF Preview")).not.toBeInTheDocument();
      expect(fetchMock).not.toHaveBeenCalled();

      fireEvent.click(openButton);
      await waitFor(() => {
        expect(fetchMock).toHaveBeenCalledTimes(1);
      });
      expect(String(fetchMock.mock.calls[0][0])).toContain(
        "/api/v1/documents/doc-pdf/download",
      );
      expect(String(fetchMock.mock.calls[0][0])).not.toContain("inline=true");
      expect(clickSpy).toHaveBeenCalledTimes(1);
      expect(revokeSpy).toHaveBeenCalledWith(
        "blob:http://localhost:3000/download-pdf",
      );
      unmount();
    } finally {
      clickSpy.mockRestore();
      if (origPdfViewerDesc) {
        Object.defineProperty(navigator, "pdfViewerEnabled", origPdfViewerDesc);
      } else {
        delete (navigator as unknown as Record<string, unknown>)
          .pdfViewerEnabled;
      }
      Object.defineProperty(URL, "createObjectURL", {
        configurable: true,
        writable: true,
        value: origCreate,
      });
      Object.defineProperty(URL, "revokeObjectURL", {
        configurable: true,
        writable: true,
        value: origRevoke,
      });
    }
  });

  it("DocumentFilePreview renders iframe when navigator.pdfViewerEnabled is true", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    const origPdfViewerDesc = Object.getOwnPropertyDescriptor(
      navigator,
      "pdfViewerEnabled",
    );
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;

    Object.defineProperty(navigator, "pdfViewerEnabled", {
      configurable: true,
      value: true,
    });
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      writable: true,
      value: vi.fn().mockReturnValue("blob:http://localhost:3000/desktop-pdf"),
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(() =>
        Promise.resolve(
          new Response(new Blob(["%PDF-1.4"], { type: "application/pdf" }), {
            status: 200,
            headers: { "Content-Type": "application/pdf" },
          }),
        ),
      ),
    );

    try {
      const { unmount } = renderWithQuery(
        <DocumentFilePreview
          documentId="doc-pdf"
          title="Desktop PDF Preview"
          originalFilename="sample.pdf"
          mimeType="application/pdf"
        />,
      );

      const iframe = await screen.findByTitle("Desktop PDF Preview");
      expect(iframe.tagName).toBe("IFRAME");
      expect(iframe).toHaveAttribute(
        "src",
        "blob:http://localhost:3000/desktop-pdf",
      );
      expect(
        screen.queryByRole("button", { name: "Open PDF" }),
      ).not.toBeInTheDocument();
      unmount();
    } finally {
      if (origPdfViewerDesc) {
        Object.defineProperty(navigator, "pdfViewerEnabled", origPdfViewerDesc);
      } else {
        delete (navigator as unknown as Record<string, unknown>)
          .pdfViewerEnabled;
      }
      Object.defineProperty(URL, "createObjectURL", {
        configurable: true,
        writable: true,
        value: origCreate,
      });
      Object.defineProperty(URL, "revokeObjectURL", {
        configurable: true,
        writable: true,
        value: origRevoke,
      });
    }
  });

  it("DocumentFilePreview keeps image preview unchanged when navigator.pdfViewerEnabled is false", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    const origPdfViewerDesc = Object.getOwnPropertyDescriptor(
      navigator,
      "pdfViewerEnabled",
    );
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;

    Object.defineProperty(navigator, "pdfViewerEnabled", {
      configurable: true,
      value: false,
    });
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      writable: true,
      value: vi.fn().mockReturnValue("blob:http://localhost:3000/preview-img"),
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      writable: true,
      value: vi.fn(),
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(() =>
        Promise.resolve(
          new Response(new Blob(["png-bytes"], { type: "image/png" }), {
            status: 200,
            headers: { "Content-Type": "image/png" },
          }),
        ),
      ),
    );

    try {
      const { unmount } = renderWithQuery(
        <DocumentFilePreview
          documentId="doc-img"
          title="Receipt Image"
          originalFilename="receipt.png"
          mimeType="image/png"
        />,
      );

      const img = await screen.findByAltText("Receipt Image");
      expect(img.tagName).toBe("IMG");
      expect(img).toHaveAttribute(
        "src",
        "blob:http://localhost:3000/preview-img",
      );
      expect(
        screen.queryByRole("button", { name: "Open PDF" }),
      ).not.toBeInTheDocument();
      unmount();
    } finally {
      if (origPdfViewerDesc) {
        Object.defineProperty(navigator, "pdfViewerEnabled", origPdfViewerDesc);
      } else {
        delete (navigator as unknown as Record<string, unknown>)
          .pdfViewerEnabled;
      }
      Object.defineProperty(URL, "createObjectURL", {
        configurable: true,
        writable: true,
        value: origCreate,
      });
      Object.defineProperty(URL, "revokeObjectURL", {
        configurable: true,
        writable: true,
        value: origRevoke,
      });
    }
  });

  it("QA-05: ChatPage passes selected document_ids when creating a scoped conversation", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    let createdPayload: { document_ids?: string[] } | null = null;

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.includes("/api/v1/documents?limit=100")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                total: 2,
                items: [
                  {
                    id: "doc-alpha",
                    organization_id: "org-1",
                    title: "Alpha Invoice",
                    original_filename: "a.pdf",
                    mime_type: "application/pdf",
                    size_bytes: 100,
                    content_sha256: "a",
                    status: "ready",
                    current_version: 1,
                    document_type_slug: "invoice",
                    uploaded_by_user_id: "u1",
                    tags: [],
                    metadata_json: {},
                    last_error: null,
                    created_at: "2026-12-01T00:00:00Z",
                    updated_at: "2026-12-01T00:00:00Z",
                  },
                  {
                    id: "doc-beta",
                    organization_id: "org-1",
                    title: "Beta Contract",
                    original_filename: "b.pdf",
                    mime_type: "application/pdf",
                    size_bytes: 100,
                    content_sha256: "b",
                    status: "ready",
                    current_version: 1,
                    document_type_slug: "contract",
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
        }
        if (url.endsWith("/api/v1/conversations") && init?.method === "POST") {
          createdPayload = JSON.parse(String(init.body)) as {
            document_ids?: string[];
          };
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "conv-1",
                title: "Scoped Session (1 doc)",
                document_ids: createdPayload.document_ids ?? [],
                created_at: "2026-12-01T00:00:00Z",
                updated_at: "2026-12-01T00:00:00Z",
              }),
              { status: 201, headers: { "Content-Type": "application/json" } },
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

    renderWithQuery(<ChatPage />);
    fireEvent.click(
      await screen.findByRole("button", { name: /Selected \(0\)/ }),
    );
    const alphaCheckbox = await screen.findByLabelText(/Alpha Invoice/);
    fireEvent.click(alphaCheckbox);
    fireEvent.click(screen.getByRole("button", { name: /New Conversation/ }));

    await waitFor(() => {
      expect(createdPayload?.document_ids).toEqual(["doc-alpha"]);
    });
  });

  it("QA-08: WorkflowsPage and SettingsPage submit PATCH edits for custom configs while locking built-in schemas", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    let patchedWf = false;
    let patchedDt = false;

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u1",
                  email: "admin@acme.com",
                  full_name: "Admin",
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
                name: "Org",
                slug: "org",
                role: "admin",
                created_at: "2026-12-01T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.endsWith("/api/v1/workflows") && !init?.method) {
          return Promise.resolve(
            new Response(
              JSON.stringify([
                {
                  id: "wf-1",
                  name: "Rule A",
                  trigger_event: "validation.failed",
                  condition_json: { document_type_slug: "invoice" },
                  actions_json: [{ type: "notify", title: "Old Alert" }],
                  is_active: true,
                  created_at: "2026-12-01T00:00:00Z",
                },
              ]),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.endsWith("/api/v1/workflows/wf-1") && init?.method === "PATCH") {
          patchedWf = true;
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "wf-1",
                name: "Rule A Edited",
                trigger_event: "document.extracted",
                condition_json: { document_type_slug: "invoice" },
                actions_json: [{ type: "notify", title: "New Alert" }],
                is_active: true,
                created_at: "2026-12-01T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.endsWith("/api/v1/document-types") && !init?.method) {
          return Promise.resolve(
            new Response(
              JSON.stringify([
                {
                  id: "dt-builtin",
                  organization_id: "org-1",
                  slug: "invoice",
                  name: "Invoice",
                  description: "Built-in invoice",
                  field_schema: [{ key: "vendor_name", type: "string" }],
                  validation_rules: [],
                  is_active: true,
                  created_at: "2026-12-01T00:00:00Z",
                },
                {
                  id: "dt-custom",
                  organization_id: "org-1",
                  slug: "purchase_order",
                  name: "Purchase Order",
                  description: "Custom PO",
                  field_schema: [{ key: "po_number", type: "string" }],
                  validation_rules: [],
                  is_active: true,
                  created_at: "2026-12-01T00:00:00Z",
                },
              ]),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (
          url.endsWith("/api/v1/document-types/dt-custom") &&
          init?.method === "PATCH"
        ) {
          patchedDt = true;
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "dt-custom",
                organization_id: "org-1",
                slug: "purchase_order",
                name: "Purchase Order v2",
                description: "Custom PO updated",
                field_schema: [{ key: "po_number", type: "string" }],
                validation_rules: [],
                is_active: true,
                created_at: "2026-12-01T00:00:00Z",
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

    const wfView = renderWithQuery(<WorkflowsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByDisplayValue("Rule A"), {
      target: { value: "Rule A Edited" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save Rule" }));
    await waitFor(() => expect(patchedWf).toBe(true));
    wfView.unmount();

    renderWithQuery(<SettingsPage />);
    const editButtons = await screen.findAllByRole("button", { name: "Edit" });
    // Built-in invoice stays locked, only custom Purchase Order exposes Edit
    expect(editButtons).toHaveLength(1);
    fireEvent.click(editButtons[0]);
    fireEvent.change(screen.getByDisplayValue("Purchase Order"), {
      target: { value: "Purchase Order v2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save Schema" }));
    await waitFor(() => expect(patchedDt).toBe(true));
  });

  it("A11y: OverviewPage and ReviewsPage contain zero nested button elements inside anchor tags", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/documents")) {
          return Promise.resolve(
            new Response(JSON.stringify({ total: 0, items: [] }), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify([
              {
                id: "rev-1",
                organization_id: "org-1",
                document_id: "doc-1",
                document_title: "Sample Invoice",
                version_number: 1,
                status: "pending",
                assigned_user_id: null,
                decision: null,
                notes: "",
                created_at: "2026-12-01T00:00:00Z",
              },
            ]),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    const { container: ovContainer } = renderWithQuery(<OverviewPage />);
    await screen.findByText("Documents Indexed");
    expect(ovContainer.querySelectorAll("a button")).toHaveLength(0);

    const { container: revContainer } = renderWithQuery(<ReviewsPage />);
    await screen.findByText("Open Workspace");
    expect(revContainer.querySelectorAll("a button")).toHaveLength(0);
  });

  it("PR1: TeamPage shows Expired status and handles 409 conflict with explicit Revoke & Resend", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    let replaceSent = false;

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.includes("/api/v1/organizations/current/members")) {
          return Promise.resolve(
            new Response(JSON.stringify([]), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            }),
          );
        }
        if (
          url.includes("/api/v1/organizations/current/invites") &&
          init?.method === "POST"
        ) {
          const body = JSON.parse(String(init.body)) as {
            email: string;
            role: string;
            replace_existing?: boolean;
          };
          if (!body.replace_existing) {
            return Promise.resolve(
              new Response(
                JSON.stringify({
                  error: {
                    code: "invite_already_pending",
                    message: "An active pending invitation already exists for active@acme.com.",
                  },
                }),
                { status: 409, headers: { "Content-Type": "application/json" } },
              ),
            );
          }
          replaceSent = true;
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "inv-new",
                organization_id: "org-1",
                email: body.email,
                role: body.role,
                expires_at: "2027-01-01T00:00:00Z",
                accepted_at: null,
                revoked_at: null,
                created_at: "2026-12-09T00:00:00Z",
                status: "pending",
              }),
              { status: 201, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.includes("/api/v1/organizations/current/invites")) {
          return Promise.resolve(
            new Response(
              JSON.stringify([
                {
                  id: "inv-exp",
                  organization_id: "org-1",
                  email: "expired@acme.com",
                  role: "reviewer",
                  expires_at: "2020-01-01T00:00:00Z",
                  accepted_at: null,
                  revoked_at: null,
                  created_at: "2019-12-25T00:00:00Z",
                  status: "expired",
                },
                {
                  id: "inv-pend",
                  organization_id: "org-1",
                  email: "active@acme.com",
                  role: "reviewer",
                  expires_at: "2027-01-01T00:00:00Z",
                  accepted_at: null,
                  revoked_at: null,
                  created_at: "2026-12-09T00:00:00Z",
                  status: "pending",
                },
              ]),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "org-1",
              name: "Org",
              slug: "org",
              role: "admin",
              created_at: "2026-12-01T00:00:00Z",
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    renderWithQuery(<TeamPage />);
    expect(await screen.findByText("Expired")).toBeInTheDocument();
    expect(screen.getByText("Pending")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Invitee Email"), {
      target: { value: "active@acme.com" },
    });
    fireEvent.submit(screen.getByLabelText("Invitee Email").closest("form")!);

    expect(
      await screen.findByText(/active pending invitation already exists/i),
    ).toBeInTheDocument();
    const resendBtns = await screen.findAllByRole("button", {
      name: /revoke & resend/i,
    });
    fireEvent.click(resendBtns[0]);
    await waitFor(() => expect(replaceSent).toBe(true));
  });

  it("PR1: ReviewWorkspacePage suppresses stale failure reason on approved tasks", async () => {
    useOrgStore.getState().setActiveOrgId("org-1");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                id: "org-1",
                name: "Org",
                slug: "org",
                role: "admin",
                created_at: "2026-12-01T00:00:00Z",
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
        }
        if (url.endsWith("/download?inline=true")) {
          return Promise.resolve(
            new Response(new Blob(["ok"], { type: "text/plain" }), {
              status: 200,
              headers: { "Content-Type": "text/plain" },
            }),
          );
        }
        return Promise.resolve(
          new Response(
            JSON.stringify({
              task: {
                id: "rev-1",
                organization_id: "org-1",
                document_id: "doc-1",
                version_number: 1,
                status: "approved",
                priority: 10,
                assigned_to_user_id: "u1",
                reason: "Missing required field: Vendor Name",
                completed_by_user_id: "u1",
                completed_at: "2026-12-09T00:00:00Z",
                created_at: "2026-12-09T00:00:00Z",
                updated_at: "2026-12-09T00:00:00Z",
              },
              document: {
                id: "doc-1",
                organization_id: "org-1",
                title: "Verified Invoice",
                original_filename: "inv.txt",
                mime_type: "text/plain",
                size_bytes: 10,
                content_sha256: "abc",
                status: "approved",
                current_version: 1,
                document_type_slug: "invoice",
                uploaded_by_user_id: "u1",
                tags: [],
                metadata_json: {},
                last_error: null,
                created_at: "2026-12-09T00:00:00Z",
                updated_at: "2026-12-09T00:00:00Z",
              },
              pages: [],
              fields: [],
              validations: [],
              decisions: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    renderWithQuery(<ReviewWorkspacePage />);
    expect(
      await screen.findByText(/Review finalized \(approved\)/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Missing required field: Vendor Name"),
    ).not.toBeInTheDocument();
  });

  it("PR1: DashboardLayout distinguishes duplicate org names via slug and uses info styling on 401", async () => {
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
    const { unmount } = renderWithQuery(
      <DashboardLayout>
        <div>Body</div>
      </DashboardLayout>,
    );
    const infoMsg = await screen.findByText(
      "Session ended. Redirecting to sign in...",
    );
    expect(infoMsg.closest('[role="alert"], [role="status"]')?.className).toContain(
      "bg-slate-50",
    );
    unmount();

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/auth/me")) {
          return Promise.resolve(
            new Response(
              JSON.stringify({
                user: {
                  id: "u1",
                  email: "a@b.com",
                  full_name: "Admin",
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
                name: "Same Name Corp",
                slug: "same-name-a111",
                role: "admin",
                created_at: "2026-12-01T00:00:00Z",
              },
              {
                id: "org-2",
                name: "Same Name Corp",
                slug: "same-name-b222",
                role: "admin",
                created_at: "2026-12-02T00:00:00Z",
              },
            ]),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }),
    );

    markTabSessionActive();
    renderWithQuery(
      <DashboardLayout>
        <div>Body</div>
      </DashboardLayout>,
    );
    const switcher = await screen.findByLabelText("Active Organization");
    await waitFor(() => {
      expect(switcher.textContent).toContain("Same Name Corp (admin · same-name-a111)");
      expect(switcher.textContent).toContain("Same Name Corp (admin · same-name-b222)");
    });
  });
});
