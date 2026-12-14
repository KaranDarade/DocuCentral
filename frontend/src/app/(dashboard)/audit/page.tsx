"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ListFilter, Sparkles } from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  AppliedAuditFiltersResponse,
  OrganizationResponse,
} from "@/types/api";
import { Alert } from "@/components/ui/alert";
import {
  appliedFiltersToFeedFilters,
  AuditEventFeed,
  type AuditEventFeedFilters,
} from "@/components/audit/audit-event-feed";
import { AuditAssistantPanel } from "@/components/audit/audit-assistant-panel";

type AuditWorkspaceTab = "log" | "assistant";

interface HandoffState {
  orgId: string | null;
  version: number;
  filters?: AuditEventFeedFilters;
}

export default function AuditPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const [activeTab, setActiveTab] = useState<AuditWorkspaceTab>("log");
  const [handoff, setHandoff] = useState<HandoffState>({
    orgId: activeOrgId,
    version: 0,
  });
  const logTabRef = useRef<HTMLButtonElement | null>(null);
  const assistantTabRef = useRef<HTMLButtonElement | null>(null);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  if (!activeOrgId) {
    return (
      <Alert variant="info">Select or create an organization first.</Alert>
    );
  }

  if (orgQuery.isLoading) {
    return <p className="text-sm text-slate-500">Checking permissions...</p>;
  }

  if (orgQuery.isError) {
    return (
      <Alert variant="error">
        {orgQuery.error instanceof ApiError
          ? orgQuery.error.message
          : "Unable to load organization details."}
      </Alert>
    );
  }

  const isAdmin = orgQuery.data?.role === "admin";
  if (!isAdmin) {
    return (
      <Alert variant="warning">
        Audit log access is restricted to organization administrators. Use the{" "}
        <Link href="/activity" className="font-medium underline">
          Personal Activity
        </Link>{" "}
        page to view your permitted activity.
      </Alert>
    );
  }

  const effectiveHandoffFilters =
    handoff.orgId === activeOrgId ? handoff.filters : undefined;
  const effectiveFeedKey = `${activeOrgId}-${handoff.orgId === activeOrgId ? handoff.version : 0}`;

  function handleOpenInAuditLog(applied: AppliedAuditFiltersResponse) {
    setHandoff((prev) => ({
      orgId: activeOrgId,
      version: prev.version + 1,
      filters: appliedFiltersToFeedFilters(applied),
    }));
    setActiveTab("log");
  }

  function switchTabAndFocus(nextTab: AuditWorkspaceTab) {
    setActiveTab(nextTab);
    if (nextTab === "log") {
      logTabRef.current?.focus();
    } else {
      assistantTabRef.current?.focus();
    }
  }

  function handleTabKeyDown(e: React.KeyboardEvent<HTMLButtonElement>) {
    if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
      e.preventDefault();
      switchTabAndFocus(activeTab === "log" ? "assistant" : "log");
    } else if (e.key === "Home") {
      e.preventDefault();
      switchTabAndFocus("log");
    } else if (e.key === "End") {
      e.preventDefault();
      switchTabAndFocus("assistant");
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-xl font-semibold text-[#111827]">Audit Log</h1>
          <p className="text-sm text-slate-600">
            Immutable, organization-scoped security and compliance event log
            with sanitized metadata.
          </p>
        </div>

        <div
          role="tablist"
          aria-label="Audit workspace views"
          className="inline-flex w-full shrink-0 rounded-lg border border-slate-200 bg-slate-100 p-1 sm:w-auto"
        >
          <button
            ref={logTabRef}
            id="audit-tab-log"
            type="button"
            role="tab"
            tabIndex={activeTab === "log" ? 0 : -1}
            aria-selected={activeTab === "log"}
            aria-controls="audit-tabpanel-log"
            onClick={() => setActiveTab("log")}
            onKeyDown={handleTabKeyDown}
            className={`inline-flex flex-1 items-center justify-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0F766E] sm:flex-initial ${
              activeTab === "log"
                ? "bg-white text-[#111827] shadow-xs"
                : "text-slate-600 hover:text-[#111827]"
            }`}
          >
            <ListFilter className="h-4 w-4 shrink-0" />
            <span>Audit Log</span>
          </button>
          <button
            ref={assistantTabRef}
            id="audit-tab-assistant"
            type="button"
            role="tab"
            tabIndex={activeTab === "assistant" ? 0 : -1}
            aria-selected={activeTab === "assistant"}
            aria-controls="audit-tabpanel-assistant"
            onClick={() => setActiveTab("assistant")}
            onKeyDown={handleTabKeyDown}
            className={`inline-flex flex-1 items-center justify-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0F766E] sm:flex-initial ${
              activeTab === "assistant"
                ? "bg-white text-[#111827] shadow-xs"
                : "text-slate-600 hover:text-[#111827]"
            }`}
          >
            <Sparkles className="h-4 w-4 shrink-0 text-[#0F766E]" />
            <span>AI Assistant</span>
          </button>
        </div>
      </div>

      {activeTab === "log" ? (
        <div
          id="audit-tabpanel-log"
          role="tabpanel"
          aria-labelledby="audit-tab-log"
          tabIndex={0}
        >
          <AuditEventFeed
            key={effectiveFeedKey}
            endpoint="/api/v1/audit/events"
            queryKeyPrefix="audit-events"
            cardTitle="Organization Audit Events"
            cardDescription="Filter by actor, action, resource type, date range, or search by filename and actor identity."
            emptyMessage="No audit events recorded yet."
            initialFilters={effectiveHandoffFilters}
          />
        </div>
      ) : (
        <div
          id="audit-tabpanel-assistant"
          role="tabpanel"
          aria-labelledby="audit-tab-assistant"
          tabIndex={0}
        >
          <AuditAssistantPanel onOpenInAuditLog={handleOpenInAuditLog} />
        </div>
      )}
    </div>
  );
}
