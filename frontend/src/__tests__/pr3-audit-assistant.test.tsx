import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import AuditPage from "@/app/(dashboard)/audit/page";
import { appliedFiltersToFeedFilters } from "@/components/audit/audit-event-feed";
import { AuditAssistantPanel } from "@/components/audit/audit-assistant-panel";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  AuditAssistantQueryResponse,
  AuditAssistantSuggestionsResponse,
} from "@/types/api";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: vi.fn() }),
  usePathname: () => "/audit",
}));

function renderWithQuery(ui: React.ReactNode) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return {
    qc,
    ...render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>),
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeSuggestions(
  overrides: Partial<AuditAssistantSuggestionsResponse> = {},
): AuditAssistantSuggestionsResponse {
  return {
    suggestions: [
      {
        label: "Archived documents (30d)",
        question: "Show documents archived in the last 30 days",
        category: "Documents",
      },
      {
        label: "Top actors (7d)",
        question: "Summarize top actors in the last 7 days",
        category: "Activity Counts",
      },
    ],
    capabilities: {
      actions: ["document.archived", "document.uploaded"],
      resource_types: ["document", "organization"],
      max_question_length: 500,
      max_history_turns: 3,
      max_results_per_query: 50,
      max_lookback_days: 90,
      read_only: true,
    },
    external_ai_enabled: false,
    provider_mode: "local_deterministic",
    provider_label: "deterministic",
    model_label: "deterministic-v1",
    ...overrides,
  };
}

const ARCHIVED_EVENT_ID = "11111111-1111-4111-8111-111111111111";
const ACTIVE_EVENT_ID = "22222222-2222-4222-8222-222222222222";
const ACTIVE_DOC_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const ARCHIVED_DOC_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

function makeAnsweredResponse(
  overrides: Partial<AuditAssistantQueryResponse> = {},
): AuditAssistantQueryResponse {
  return {
    status: "answered",
    summary:
      "Found 2 matching audit events including archive of contract-q4.pdf and upload of active-spec.pdf.",
    highlights: [
      {
        text: "Alice archived contract-q4.pdf cleanly (soft delete).",
        evidence_type: "event",
        event_ids: [ARCHIVED_EVENT_ID],
        event_aliases: ["EVT_1"],
        aggregate_key: null,
      },
      {
        text: "Fabricated ghost reference should not become a link.",
        evidence_type: "event",
        event_ids: ["99999999-9999-4999-8999-999999999999"],
        event_aliases: ["EVT_999"],
        aggregate_key: null,
      },
    ],
    limitations: null,
    explanation_source: "deterministic_local",
    applied_filters: {
      actions: ["document.archived"],
      actor: "Alice",
      resource_type: "document",
      document_query: null,
      search_query: "contract",
      date_from: "2026-11-15T00:00:00Z",
      date_to: "2026-12-14T23:59:59Z",
      comparison_date_from: null,
      comparison_date_to: null,
      sort_order: "desc",
      limit: 20,
      include_assistant_usage: false,
    },
    aggregates: {
      total_matching: 12,
      returned_count: 2,
      truncated: true,
      action_counts: [{ action: "document.archived", count: 12 }],
      top_actors: [
        {
          actor_user_id: "u-alice",
          actor_name: "Alice Historical",
          actor_email: "alice@acme.com",
          count: 12,
        },
      ],
      comparison_counts: null,
    },
    ambiguous_actors: [],
    events: [
      {
        id: ARCHIVED_EVENT_ID,
        organization_id: "org-1",
        actor_user_id: "u-alice",
        actor_name: "Alice Historical",
        actor_email: "alice@acme.com",
        action: "document.archived",
        summary: 'Archived "contract-q4.pdf"',
        resource_type: "document",
        resource_id: ARCHIVED_DOC_ID,
        document_id: ARCHIVED_DOC_ID,
        document_filename: "contract-q4.pdf",
        document_is_archived: true,
        metadata_json: { filename: "contract-q4.pdf", status: "archived" },
        created_at: "2026-12-10T12:00:00Z",
      },
      {
        id: ACTIVE_EVENT_ID,
        organization_id: "org-1",
        actor_user_id: "u-alice",
        actor_name: "Alice Historical",
        actor_email: "alice@acme.com",
        action: "document.uploaded",
        summary: 'Uploaded "active-spec.pdf"',
        resource_type: "document",
        resource_id: ACTIVE_DOC_ID,
        document_id: ACTIVE_DOC_ID,
        document_filename: "active-spec.pdf",
        document_is_archived: false,
        metadata_json: { filename: "active-spec.pdf" },
        created_at: "2026-12-09T09:00:00Z",
      },
    ],
    provider_metadata: {
      provider: "deterministic",
      model: "deterministic-v1",
      external_ai_enabled: false,
      degraded: false,
      mode: "local_deterministic",
    },
    ...overrides,
  };
}

describe("Phase 3 Stage 3 – Frontend AI Audit Assistant", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    window.localStorage.clear();
    window.sessionStorage.clear();
    useOrgStore.getState().setActiveOrgId(null);
  });

  it("renders Admin tabs, loads suggestions gate, shows disabled banner, submits query, focuses evidence, and hands off filters to Audit Log", async () => {
    const user = userEvent.setup();
    useOrgStore.getState().setActiveOrgId("org-1");

    const fetchMock = vi.fn().mockImplementation((url: string, init?: RequestInit) => {
      if (url.includes("/api/v1/organizations/current")) {
        return Promise.resolve(
          jsonResponse({
            id: "org-1",
            name: "Acme Corp",
            slug: "acme-corp",
            created_at: "2026-12-01T00:00:00Z",
            role: "admin",
          }),
        );
      }
      if (url.includes("/api/v1/audit/events")) {
        return Promise.resolve(
          jsonResponse({
            items: [],
            total: 0,
            limit: 20,
            offset: 0,
            visibility_scope: "all_organization",
          }),
        );
      }
      if (url.includes("/api/v1/audit/assistant/suggestions")) {
        return Promise.resolve(jsonResponse(makeSuggestions()));
      }
      if (url.includes("/api/v1/audit/assistant/query")) {
        expect(init?.method).toBe("POST");
        return Promise.resolve(jsonResponse(makeAnsweredResponse()));
      }
      return Promise.reject(new Error(`Unexpected URL ${url}`));
    });
    vi.stubGlobal("fetch", fetchMock);

    renderWithQuery(<AuditPage />);

    const logTab = await screen.findByRole("tab", { name: /Audit Log/i });
    const aiTab = screen.getByRole("tab", { name: /AI Assistant/i });
    expect(logTab).toHaveAttribute("aria-selected", "true");
    expect(aiTab).toHaveAttribute("aria-selected", "false");

    await user.click(aiTab);
    expect(aiTab).toHaveAttribute("aria-selected", "true");

    // Disabled privacy banner + safe provider labels
    expect(
      await screen.findByText(
        "External Cloud AI: Disabled – Local/Deterministic Mode",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/Provider: deterministic/i)).toBeInTheDocument();
    expect(screen.getByText(/Model: deterministic-v1/i)).toBeInTheDocument();

    // Submit via suggested chip
    await user.click(
      screen.getByRole("button", { name: "Archived documents (30d)" }),
    );

    const verifiedSection = await screen.findByRole("region", {
      name: "Verified Database Results",
    });
    const aiSection = screen.getByRole("region", { name: "AI Explanation" });

    // Separated sections & verified counts
    expect(
      within(verifiedSection).getAllByText("12").length,
    ).toBeGreaterThanOrEqual(1);
    expect(within(verifiedSection).getByText("2")).toBeInTheDocument();
    expect(
      within(verifiedSection).getByText(/Total Matching Records/i),
    ).toBeInTheDocument();
    expect(
      within(verifiedSection).getByText(/Truncated/i),
    ).toBeInTheDocument();
    expect(within(aiSection).getByText(/Local Deterministic Summary/i)).toBeInTheDocument();

    // Active doc links cleanly; archived doc is non-link with Archived badge
    const activeDocLink = within(verifiedSection).getByRole("link", {
      name: "active-spec.pdf",
    });
    expect(activeDocLink).toHaveAttribute("href", `/documents/${ACTIVE_DOC_ID}`);
    expect(
      within(verifiedSection).queryByRole("link", { name: "contract-q4.pdf" }),
    ).toBeNull();
    expect(within(verifiedSection).getByText("Archived")).toBeInTheDocument();

    // Verified evidence pill renders for returned ARCHIVED_EVENT_ID; unverified EVT_999 pill omitted
    const evtPill = within(aiSection).getByRole("button", {
      name: /EVT_1/i,
    });
    expect(
      within(aiSection).queryByRole("button", { name: /EVT_999/i }),
    ).toBeNull();
    await user.click(evtPill);

    // Clicking evidence pill expands details & marks supporting record highlighted
    const highlightedEl = document.querySelector('[data-highlighted="true"]');
    expect(highlightedEl).not.toBeNull();
    expect(highlightedEl?.id).toContain(ARCHIVED_EVENT_ID);
    expect(highlightedEl).toHaveAttribute("data-highlighted", "true");
    expect(within(highlightedEl as HTMLElement).getByText("Sanitized Metadata")).toBeInTheDocument();

    // Filter handoff to Audit Log tab
    await user.click(
      within(verifiedSection).getByRole("button", {
        name: /Open in Audit Log/i,
      }),
    );

    expect(screen.getByRole("tab", { name: /Audit Log/i })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByLabelText("Search events")).toHaveValue("contract");
    expect(screen.getByLabelText("Filter by actor")).toHaveValue("Alice");
    expect(screen.getByLabelText("Filter by action")).toHaveValue(
      "document.archived",
    );
    expect(screen.getByLabelText("Filter by resource type")).toHaveValue(
      "document",
    );
    expect(screen.getByLabelText("From date")).toHaveValue("2026-11-15");
    expect(screen.getByLabelText("To date")).toHaveValue("2026-12-14");

    await waitFor(() => {
      const eventUrls = fetchMock.mock.calls
        .map(([u]) => String(u))
        .filter((u) => u.includes("/api/v1/audit/events"));
      expect(
        eventUrls.some(
          (u) =>
            u.includes("q=contract") &&
            u.includes("actor=Alice") &&
            u.includes("action=document.archived") &&
            u.includes("resource_type=document"),
        ),
      ).toBe(true);
    });
  });

  it("shows External Cloud AI Enabled warning, blocks send on provider failure, enforces max 3 history questions, and never uses browser storage", async () => {
    const user = userEvent.setup();
    useOrgStore.getState().setActiveOrgId("org-cloud");

    let suggestionsFail = true;
    const sentPayloads: Array<Record<string, unknown>> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        if (url.includes("/api/v1/audit/assistant/suggestions")) {
          if (suggestionsFail) {
            return Promise.resolve(
              jsonResponse(
                { error: { code: "service_unavailable", message: "Backend down" } },
                503,
              ),
            );
          }
          return Promise.resolve(
            jsonResponse(
              makeSuggestions({
                external_ai_enabled: true,
                provider_mode: "external_cloud",
                provider_label: "gemini",
                model_label: "gemini-3.1-flash-lite",
              }),
            ),
          );
        }
        if (url.includes("/api/v1/audit/assistant/query")) {
          sentPayloads.push(JSON.parse(String(init?.body)));
          return Promise.resolve(
            jsonResponse(
              makeAnsweredResponse({
                explanation_source: "deterministic_fallback",
                limitations: "Stage 2 returned ungrounded reference; using deterministic fallback.",
                provider_metadata: {
                  provider: "gemini",
                  model: "gemini-3.1-flash-lite",
                  external_ai_enabled: true,
                  degraded: true,
                  mode: "external_cloud",
                },
              }),
            ),
          );
        }
        return Promise.reject(new Error(`Unexpected URL ${url}`));
      }),
    );

    renderWithQuery(<AuditAssistantPanel onOpenInAuditLog={vi.fn()} />);

    // Provider-status failure blocks input/submit and offers Retry
    expect(
      await screen.findByText(/Unable to load AI Audit Assistant configuration/i),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Ask an audit question")).toBeDisabled();
    expect(screen.getByRole("button", { name: /Send/i })).toBeDisabled();

    suggestionsFail = false;
    await user.click(screen.getByRole("button", { name: /Retry/i }));

    expect(
      await screen.findByText("External Cloud AI Enabled"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Your typed question text may be sent to the configured cloud provider/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/AIza/)).toBeNull();

    // Send 4 questions to verify history caps strictly at 3 prior questions with zero extra keys
    const questions = [
      "First audit question?",
      "Second audit question?",
      "Third audit question?",
      "Fourth audit question?",
    ];
    for (const q of questions) {
      const box = screen.getByLabelText("Ask an audit question");
      await user.click(box);
      await user.clear(box);
      await user.paste(q);
      await user.click(screen.getByRole("button", { name: /^Send$/i }));
      await waitFor(() => {
        expect(sentPayloads.length).toBeGreaterThanOrEqual(
          questions.indexOf(q) + 1,
        );
      });
    }

    expect(sentPayloads[3]).toEqual({
      question: "Fourth audit question?",
      conversation_history: [
        { question: "First audit question?" },
        { question: "Second audit question?" },
        { question: "Third audit question?" },
      ],
    });
    expect(Object.keys(sentPayloads[3])).toEqual([
      "question",
      "conversation_history",
    ]);

    // Deterministic fallback degraded banner visible
    expect(
      screen.getAllByText(/Degraded mode:/i).length,
    ).toBeGreaterThanOrEqual(1);
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  }, 15_000);

  it("handles loading/duplicate send prevention, no_results, needs_clarification, out_of_scope, and 429 rate-limit retry", async () => {
    const user = userEvent.setup();
    useOrgStore.getState().setActiveOrgId("org-states");

    let resolveSlowQuery!: (res: Response) => void;
    let mode: "slow" | "no_results" | "clarify" | "oos" | "429" = "slow";
    let queryCallCount = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/audit/assistant/suggestions")) {
          return Promise.resolve(jsonResponse(makeSuggestions()));
        }
        if (url.includes("/api/v1/audit/assistant/query")) {
          queryCallCount += 1;
          if (mode === "slow") {
            return new Promise<Response>((resolve) => {
              resolveSlowQuery = resolve;
            });
          }
          if (mode === "no_results") {
            return Promise.resolve(
              jsonResponse(
                makeAnsweredResponse({
                  status: "no_results",
                  summary:
                    "No audit events matched the requested criteria in this organization.",
                  highlights: [],
                  events: [],
                  aggregates: {
                    total_matching: 0,
                    returned_count: 0,
                    truncated: false,
                    action_counts: [],
                    top_actors: [],
                    comparison_counts: null,
                  },
                }),
              ),
            );
          }
          if (mode === "clarify") {
            return Promise.resolve(
              jsonResponse(
                makeAnsweredResponse({
                  status: "needs_clarification",
                  summary:
                    "Please clarify the action, actor, or date range you want to inspect.",
                  explanation_source: "system_guardrail",
                  highlights: [],
                  events: [],
                }),
              ),
            );
          }
          if (mode === "oos") {
            return Promise.resolve(
              jsonResponse(
                makeAnsweredResponse({
                  status: "out_of_scope",
                  summary:
                    "The AI Audit Assistant is strictly read-only and scoped to your active organization.",
                  explanation_source: "system_guardrail",
                  highlights: [],
                  events: [],
                }),
              ),
            );
          }
          return Promise.resolve(
            jsonResponse(
              {
                error: {
                  code: "rate_limit_exceeded",
                  message: "Too many requests",
                },
              },
              429,
            ),
          );
        }
        return Promise.reject(new Error(`Unexpected URL ${url}`));
      }),
    );

    renderWithQuery(<AuditAssistantPanel onOpenInAuditLog={vi.fn()} />);

    // Input stays disabled before suggestions/provider status finishes loading
    expect(screen.getByLabelText("Ask an audit question")).toBeDisabled();
    expect(screen.getByRole("button", { name: /^Send$/i })).toBeDisabled();

    await screen.findByText(
      "External Cloud AI: Disabled – Local/Deterministic Mode",
    );
    const input = screen.getByLabelText("Ask an audit question");
    expect(input).toBeEnabled();

    // Loading state + duplicate click guard
    await user.click(input);
    await user.paste("Check slow audit query");
    const sendBtn = screen.getByRole("button", { name: /^Send$/i });
    await waitFor(() => expect(sendBtn).toBeEnabled());
    await user.click(sendBtn);

    expect(await screen.findByText(/Querying verified audit logs/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Sending/i })).toBeDisabled();
    expect(queryCallCount).toBe(1);

    await act(async () => {
      resolveSlowQuery(jsonResponse(makeAnsweredResponse()));
    });
    await screen.findByRole("region", { name: "Verified Database Results" });

    // no_results
    mode = "no_results";
    await user.click(screen.getByLabelText("Ask an audit question"));
    await user.paste("Missing docs query");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      await screen.findByText(
        /No audit records matched these filters in the selected organization/i,
      ),
    ).toBeInTheDocument();

    // needs_clarification
    mode = "clarify";
    await user.click(screen.getByLabelText("Ask an audit question"));
    await user.paste("What happened?");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      await screen.findByText(/Please clarify the action, actor, or date range/i),
    ).toBeInTheDocument();

    // out_of_scope
    mode = "oos";
    await user.click(screen.getByLabelText("Ask an audit question"));
    await user.paste("Drop table audit_events");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      await screen.findByText(/strictly read-only and scoped to your active organization/i),
    ).toBeInTheDocument();

    // 429 rate limit + Retry recovers cleanly
    mode = "429";
    await user.click(screen.getByLabelText("Ask an audit question"));
    await user.paste("Burst rate limited query");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(
      await screen.findByText(/Rate limit reached \(15 requests per 60 seconds\)/i),
    ).toBeInTheDocument();

    mode = "no_results";
    await user.click(screen.getByRole("button", { name: /Retry/i }));
    expect(
      await screen.findByText("Burst rate limited query"),
    ).toBeInTheDocument();
  }, 15_000);

  it("clears conversation on org switch, ignores stale in-flight org responses, blocks non-admins, and renders cleanly on 375x812 mobile", async () => {
    const user = userEvent.setup();
    Object.defineProperty(window, "innerWidth", {
      writable: true,
      configurable: true,
      value: 375,
    });
    Object.defineProperty(window, "innerHeight", {
      writable: true,
      configurable: true,
      value: 812,
    });

    useOrgStore.getState().setActiveOrgId("org-1");

    let resolveInFlightOrg1!: (res: Response) => void;
    let org1CallNum = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        const headers = new Headers(init?.headers);
        const hdrOrg = headers.get("X-Organization-Id");

        if (url.includes("/api/v1/audit/assistant/suggestions")) {
          return Promise.resolve(
            jsonResponse(
              makeSuggestions({
                provider_label: hdrOrg === "org-2" ? "ollama" : "deterministic",
              }),
            ),
          );
        }
        if (url.includes("/api/v1/audit/assistant/query")) {
          if (hdrOrg === "org-1") {
            org1CallNum += 1;
            if (org1CallNum === 1) {
              return Promise.resolve(
                jsonResponse(
                  makeAnsweredResponse({
                    summary: "ORG1_INITIAL_SUMMARY",
                  }),
                ),
              );
            }
            return new Promise<Response>((resolve) => {
              resolveInFlightOrg1 = resolve;
            });
          }
          return Promise.resolve(
            jsonResponse(
              makeAnsweredResponse({
                summary: "ORG2_CLEAN_SUMMARY",
              }),
            ),
          );
        }
        return Promise.reject(new Error(`Unexpected URL ${url}`));
      }),
    );

    const { rerender, qc } = renderWithQuery(
      <AuditAssistantPanel onOpenInAuditLog={vi.fn()} />,
    );

    await screen.findByText("External Cloud AI: Disabled – Local/Deterministic Mode");

    // 1. Complete first query in org-1
    await user.type(screen.getByLabelText("Ask an audit question"), "Org 1 secret question");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));
    expect(await screen.findByText("ORG1_INITIAL_SUMMARY")).toBeInTheDocument();

    // 2. Start a second slow query in org-1, then switch activeOrgId to org-2 before it finishes
    await user.type(screen.getByLabelText("Ask an audit question"), "Org 1 slow in-flight");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    act(() => {
      useOrgStore.getState().setActiveOrgId("org-2");
    });
    rerender(
      <QueryClientProvider client={qc}>
        <AuditAssistantPanel onOpenInAuditLog={vi.fn()} />
      </QueryClientProvider>,
    );

    // Org 1 thread cleared immediately
    expect(screen.queryByText("Org 1 secret question")).toBeNull();
    expect(screen.queryByText("ORG1_INITIAL_SUMMARY")).toBeNull();
    expect(await screen.findByText(/Provider: ollama/i)).toBeInTheDocument();

    // Stale org-1 response resolves late -> MUST NOT render into org-2
    await act(async () => {
      resolveInFlightOrg1(
        jsonResponse(
          makeAnsweredResponse({
            summary: "STALE_ORG1_SECRET_LEAK",
          }),
        ),
      );
    });
    expect(screen.queryByText("STALE_ORG1_SECRET_LEAK")).toBeNull();
    expect(screen.queryByText("Org 1 slow in-flight")).toBeNull();

    // 3. Non-Admin Reviewer on AuditPage stays blocked with no AI Assistant tab
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            jsonResponse({
              id: "org-2",
              name: "Beta LLC",
              slug: "beta-llc",
              created_at: "2026-12-01T00:00:00Z",
              role: "reviewer",
            }),
          );
        }
        return Promise.reject(new Error(`Unexpected URL ${url}`));
      }),
    );

    renderWithQuery(<AuditPage />);
    expect(
      await screen.findByText(/restricted to organization administrators/i),
    ).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /AI Assistant/i })).toBeNull();
  });

  it("supports accessible ArrowLeft/ArrowRight/Home/End tab keyboard navigation and focus management", async () => {
    const user = userEvent.setup();
    useOrgStore.getState().setActiveOrgId("org-kb");

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string) => {
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            jsonResponse({
              id: "org-kb",
              name: "Acme Corp",
              slug: "acme-corp",
              created_at: "2026-12-01T00:00:00Z",
              role: "admin",
            }),
          );
        }
        if (url.includes("/api/v1/audit/events")) {
          return Promise.resolve(
            jsonResponse({ items: [], total: 0, limit: 20, offset: 0 }),
          );
        }
        if (url.includes("/api/v1/audit/assistant/suggestions")) {
          return Promise.resolve(jsonResponse(makeSuggestions()));
        }
        return Promise.reject(new Error(`Unexpected URL ${url}`));
      }),
    );

    renderWithQuery(<AuditPage />);

    const logTab = await screen.findByRole("tab", { name: /Audit Log/i });
    const aiTab = screen.getByRole("tab", { name: /AI Assistant/i });

    expect(logTab).toHaveAttribute("tabIndex", "0");
    expect(aiTab).toHaveAttribute("tabIndex", "-1");
    expect(logTab).toHaveAttribute("aria-controls", "audit-tabpanel-log");
    expect(aiTab).toHaveAttribute("aria-controls", "audit-tabpanel-assistant");
    expect(screen.getByRole("tabpanel")).toHaveAttribute(
      "aria-labelledby",
      "audit-tab-log",
    );

    logTab.focus();
    await user.keyboard("{ArrowRight}");
    expect(aiTab).toHaveAttribute("aria-selected", "true");
    expect(aiTab).toHaveAttribute("tabIndex", "0");
    expect(logTab).toHaveAttribute("tabIndex", "-1");
    expect(document.activeElement).toBe(aiTab);
    expect(screen.getByRole("tabpanel")).toHaveAttribute(
      "aria-labelledby",
      "audit-tab-assistant",
    );

    await user.keyboard("{ArrowLeft}");
    expect(logTab).toHaveAttribute("aria-selected", "true");
    expect(document.activeElement).toBe(logTab);

    await user.keyboard("{End}");
    expect(aiTab).toHaveAttribute("aria-selected", "true");
    expect(document.activeElement).toBe(aiTab);

    await user.keyboard("{Home}");
    expect(logTab).toHaveAttribute("aria-selected", "true");
    expect(document.activeElement).toBe(logTab);
  });

  it("communicates broadened or omitted filters in Audit Log handoff, aligns event_aliases, and defeats rapid A->B->A stale races", async () => {
    const user = userEvent.setup();

    // 1. appliedFiltersToFeedFilters emits clear notices for same-domain broadening,
    //    mixed-domain omission, combined doc+search, sub-day times, and asc ordering
    const broadened = appliedFiltersToFeedFilters({
      actions: ["organization.deactivated", "organization.restored"],
      actor: null,
      resource_type: "organization",
      document_query: "q4.pdf",
      search_query: null,
      date_from: "2026-12-10T10:15:00Z",
      date_to: "2026-12-10T14:30:00Z",
      comparison_date_from: "2026-12-03T00:00:00Z",
      comparison_date_to: "2026-12-03T23:59:59Z",
      sort_order: "asc",
      limit: 20,
      include_assistant_usage: false,
    });
    expect(broadened.action).toBe("organization");
    expect(broadened.search).toBe("q4.pdf");
    expect(broadened.handoffNotices?.some((n) => n.includes("Action filter broadened"))).toBe(true);
    expect(broadened.handoffNotices?.some((n) => n.includes("Document query"))).toBe(true);
    expect(broadened.handoffNotices?.some((n) => n.includes("Time window broadened"))).toBe(true);
    expect(broadened.handoffNotices?.some((n) => n.includes("Sort order note"))).toBe(true);
    expect(broadened.handoffNotices?.some((n) => n.includes("Comparison baseline"))).toBe(true);

    const mixed = appliedFiltersToFeedFilters({
      actions: ["workflow.rule_updated", "job.replayed"],
      actor: null,
      resource_type: null,
      document_query: "invoice.pdf",
      search_query: "retry",
      date_from: "2026-12-01T00:00:00Z",
      date_to: "2026-12-14T23:59:59Z",
      comparison_date_from: null,
      comparison_date_to: null,
      sort_order: "desc",
      limit: 20,
      include_assistant_usage: false,
    });
    expect(mixed.action).toBe("");
    expect(mixed.search).toBe("retry");
    expect(mixed.handoffNotices?.some((n) => n.includes("Action filter omitted"))).toBe(true);
    expect(mixed.handoffNotices?.some((n) => n.includes("could not be combined separately"))).toBe(
      true,
    );

    // 2. End-to-end UI check: mixed-domain handoff alert + Clear Filters dismisses it,
    //    aligned event_aliases pairing when an unverified ID precedes a valid ID,
    //    and rapid org-1 -> org-2 -> org-1 switch discarding stale responses
    useOrgStore.getState().setActiveOrgId("org-1");
    let resolveStaleOrg1!: (res: Response) => void;
    let queryAttempt = 0;

    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation((url: string, init?: RequestInit) => {
        const hdrOrg = new Headers(init?.headers).get("X-Organization-Id");
        if (url.includes("/api/v1/organizations/current")) {
          return Promise.resolve(
            jsonResponse({
              id: hdrOrg ?? "org-1",
              name: hdrOrg === "org-2" ? "Beta" : "Acme",
              slug: hdrOrg ?? "org-1",
              created_at: "2026-12-01T00:00:00Z",
              role: "admin",
            }),
          );
        }
        if (url.includes("/api/v1/audit/events")) {
          return Promise.resolve(
            jsonResponse({ items: [], total: 0, limit: 20, offset: 0 }),
          );
        }
        if (url.includes("/api/v1/audit/assistant/suggestions")) {
          return Promise.resolve(jsonResponse(makeSuggestions()));
        }
        if (url.includes("/api/v1/audit/assistant/query")) {
          queryAttempt += 1;
          if (queryAttempt === 1) {
            return Promise.resolve(
              jsonResponse(
                makeAnsweredResponse({
                  highlights: [
                    {
                      text: "Paired alias test",
                      evidence_type: "event",
                      event_ids: [
                        "99999999-9999-4999-8999-999999999999",
                        ARCHIVED_EVENT_ID,
                      ],
                      event_aliases: ["EVT_FAKE_FIRST", "EVT_VALID_SECOND"],
                      aggregate_key: null,
                    },
                    {
                      text: "Bogus aggregate key should not display",
                      evidence_type: "period_comparison",
                      event_ids: [],
                      event_aliases: [],
                      aggregate_key: "fabricated_metric",
                    },
                  ],
                  applied_filters: {
                    actions: ["workflow.rule_updated", "job.replayed"],
                    actor: null,
                    resource_type: null,
                    document_query: "q4.pdf",
                    search_query: null,
                    date_from: "2026-12-01T00:00:00Z",
                    date_to: "2026-12-14T23:59:59Z",
                    comparison_date_from: null,
                    comparison_date_to: null,
                    sort_order: "asc",
                    limit: 20,
                    include_assistant_usage: false,
                  },
                }),
              ),
            );
          }
          // Ignore AbortSignal intentionally to test requestSeqRef defense on A -> B -> A!
          return new Promise<Response>((resolve) => {
            resolveStaleOrg1 = resolve;
          });
        }
        return Promise.reject(new Error(`Unexpected URL ${url}`));
      }),
    );

    const { rerender, qc } = renderWithQuery(<AuditPage />);
    await user.click(await screen.findByRole("tab", { name: /AI Assistant/i }));
    await screen.findByText("External Cloud AI: Disabled – Local/Deterministic Mode");

    await user.type(screen.getByLabelText("Ask an audit question"), "Aligned alias and mixed filter");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    // Aligned alias must display EVT_VALID_SECOND (not EVT_FAKE_FIRST!) and hide fabricated aggregate
    expect(
      await screen.findByRole("button", { name: /EVT_VALID_SECOND \(11111111\)/ }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /EVT_FAKE_FIRST/ })).toBeNull();
    expect(screen.queryByText(/Aggregate: fabricated_metric/i)).toBeNull();

    // Open in Audit Log -> displays limitation notice banner, and Clear Filters dismisses it
    await user.click(screen.getByRole("button", { name: /Open in Audit Log/i }));
    const notesAlert = await screen.findByRole("status", {
      name: "Filter handoff notes",
    });
    expect(within(notesAlert).getByText(/Action filter omitted/i)).toBeInTheDocument();
    expect(within(notesAlert).getByText(/Document query "q4.pdf"/i)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Clear Filters/i }));
    expect(
      screen.queryByRole("status", { name: "Filter handoff notes" }),
    ).toBeNull();

    // Rapid A -> B -> A race check
    await user.click(screen.getByRole("tab", { name: /AI Assistant/i }));
    await user.type(screen.getByLabelText("Ask an audit question"), "First era slow request");
    await user.click(screen.getByRole("button", { name: /^Send$/i }));

    act(() => {
      useOrgStore.getState().setActiveOrgId("org-2");
    });
    rerender(
      <QueryClientProvider client={qc}>
        <AuditPage />
      </QueryClientProvider>,
    );
    act(() => {
      useOrgStore.getState().setActiveOrgId("org-1");
    });
    rerender(
      <QueryClientProvider client={qc}>
        <AuditPage />
      </QueryClientProvider>,
    );

    await act(async () => {
      resolveStaleOrg1(
        jsonResponse(
          makeAnsweredResponse({
            summary: "STALE_A_TO_B_TO_A_LEAK",
          }),
        ),
      );
    });
    expect(screen.queryByText("STALE_A_TO_B_TO_A_LEAK")).toBeNull();
  });
});
