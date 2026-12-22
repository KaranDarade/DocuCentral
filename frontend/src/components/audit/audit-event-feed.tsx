"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  AppliedAuditFiltersResponse,
  AuditEventListResponse,
  AuditEventResponse,
} from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { AuditEventRow } from "@/components/audit/audit-event-row";

export interface AuditEventFeedFilters {
  search?: string;
  actor?: string;
  action?: string;
  resourceType?: string;
  dateFrom?: string;
  dateTo?: string;
  handoffNotices?: string[];
}

export function appliedFiltersToFeedFilters(
  applied: AppliedAuditFiltersResponse,
): AuditEventFeedFilters {
  const notices: string[] = [];

  let action = "";
  if (applied.actions.length === 1) {
    action = applied.actions[0];
  } else if (applied.actions.length > 1) {
    const prefixes = new Set(
      applied.actions.map((item) => item.split(".")[0]).filter(Boolean),
    );
    if (prefixes.size === 1) {
      const prefix = Array.from(prefixes)[0] ?? "";
      action = prefix;
      notices.push(
        `Action filter broadened: multiple specific actions (${applied.actions.join(", ")}) were mapped to prefix "${prefix}" because the Audit Log selector accepts a single action.`,
      );
    } else {
      notices.push(
        `Action filter omitted: mixed-domain actions (${applied.actions.join(", ")}) cannot be narrowed simultaneously in the single-action Audit Log selector.`,
      );
    }
  }

  let search = "";
  if (applied.search_query && applied.document_query) {
    search = applied.search_query;
    notices.push(
      `Document filter "${applied.document_query}" could not be combined separately alongside search "${applied.search_query}".`,
    );
  } else if (applied.search_query) {
    search = applied.search_query;
  } else if (applied.document_query) {
    search = applied.document_query;
    notices.push(
      `Document query "${applied.document_query}" was placed into general Audit Log search (matches filenames, titles, actors, and IDs).`,
    );
  }

  const dateFrom = applied.date_from ? applied.date_from.slice(0, 10) : "";
  const dateTo = applied.date_to ? applied.date_to.slice(0, 10) : "";
  const hasSubDayStart =
    Boolean(applied.date_from) &&
    !/T00:00:00(\.0+)?(Z|\+00:00)$/.test(applied.date_from ?? "");
  const hasSubDayEnd =
    Boolean(applied.date_to) &&
    !/T23:59:59(\.999\d*)?(Z|\+00:00)$/.test(applied.date_to ?? "");
  if (hasSubDayStart || hasSubDayEnd) {
    notices.push(
      `Time window broadened to full UTC day boundaries (${dateFrom || "start"} to ${dateTo || "now"}) in the Audit Log date inputs.`,
    );
  }

  if (applied.sort_order === "asc") {
    notices.push(
      "Sort order note: Audit Log always displays newest events first (oldest-first assistant ordering is not applied).",
    );
  }

  if (applied.comparison_date_from && applied.comparison_date_to) {
    notices.push(
      `Comparison baseline (${applied.comparison_date_from.slice(0, 10)} to ${applied.comparison_date_to.slice(0, 10)}) is not overlaid in Audit Log.`,
    );
  }

  return {
    search,
    actor: applied.actor ?? "",
    action,
    resourceType: applied.resource_type ?? "",
    dateFrom,
    dateTo,
    handoffNotices: notices,
  };
}

interface AuditEventFeedProps {
  endpoint: string;
  queryKeyPrefix: string;
  cardTitle: string;
  cardDescription: string;
  emptyMessage: string;
  enabled?: boolean;
  hideActorFilter?: boolean;
  initialFilters?: AuditEventFeedFilters;
}

const ACTION_OPTIONS = [
  { value: "", label: "All actions" },
  { value: "document", label: "Document events (all)" },
  { value: "document.uploaded", label: "document.uploaded" },
  { value: "document.parsed", label: "document.parsed" },
  { value: "document.extracted", label: "document.extracted" },
  { value: "document.updated", label: "document.updated" },
  { value: "document.archived", label: "document.archived" },
  { value: "document.permanently_deleted", label: "document.permanently_deleted" },
  { value: "document.reprocess_enqueued", label: "document.reprocess_enqueued" },
  { value: "review", label: "Review events (all)" },
  { value: "review.claimed", label: "review.claimed" },
  { value: "review.approve", label: "review.approve" },
  { value: "review.reject", label: "review.reject" },
  { value: "workflow", label: "Workflow events (all)" },
  { value: "document_type", label: "Document type events (all)" },
  { value: "organization", label: "Organization & team events (all)" },
  { value: "rag", label: "Knowledge base events (all)" },
  { value: "job", label: "Background job events (all)" },
  { value: "audit", label: "Audit assistant events (all)" },
  { value: "audit.assistant_queried", label: "audit.assistant_queried" },
];

const RESOURCE_OPTIONS = [
  { value: "", label: "All resource types" },
  { value: "document", label: "document" },
  { value: "review_task", label: "review_task" },
  { value: "conversation", label: "conversation" },
  { value: "rag_search", label: "rag_search" },
  { value: "workflow_rule", label: "workflow_rule" },
  { value: "document_type", label: "document_type" },
  { value: "organization", label: "organization" },
  { value: "organization_member", label: "organization_member" },
  { value: "organization_invite", label: "organization_invite" },
  { value: "processing_job", label: "processing_job" },
  { value: "audit_assistant", label: "audit_assistant" },
];

export function AuditEventFeed({
  endpoint,
  queryKeyPrefix,
  cardTitle,
  cardDescription,
  emptyMessage,
  enabled = true,
  hideActorFilter = false,
  initialFilters,
}: AuditEventFeedProps) {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);

  const [search, setSearch] = useState(initialFilters?.search ?? "");
  const [actorFilter, setActorFilter] = useState(initialFilters?.actor ?? "");
  const [actionFilter, setActionFilter] = useState(initialFilters?.action ?? "");
  const [resourceFilter, setResourceFilter] = useState(
    initialFilters?.resourceType ?? "",
  );
  const [dateFrom, setDateFrom] = useState(initialFilters?.dateFrom ?? "");
  const [dateTo, setDateTo] = useState(initialFilters?.dateTo ?? "");
  const [handoffNotices, setHandoffNotices] = useState<string[]>(
    initialFilters?.handoffNotices ?? [],
  );
  const [limit, setLimit] = useState(20);
  const [offset, setOffset] = useState(0);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});

  const hasCustomActionOption =
    Boolean(actionFilter) &&
    !ACTION_OPTIONS.some((opt) => opt.value === actionFilter);
  const effectiveActionOptions = hasCustomActionOption
    ? [...ACTION_OPTIONS, { value: actionFilter, label: actionFilter }]
    : ACTION_OPTIONS;

  const hasCustomResourceOption =
    Boolean(resourceFilter) &&
    !RESOURCE_OPTIONS.some((opt) => opt.value === resourceFilter);
  const effectiveResourceOptions = hasCustomResourceOption
    ? [...RESOURCE_OPTIONS, { value: resourceFilter, label: resourceFilter }]
    : RESOURCE_OPTIONS;

  const params = new URLSearchParams();
  params.set("limit", String(limit));
  params.set("offset", String(offset));
  if (search.trim()) params.set("q", search.trim());
  if (!hideActorFilter && actorFilter.trim()) params.set("actor", actorFilter.trim());
  if (actionFilter) params.set("action", actionFilter);
  if (resourceFilter) params.set("resource_type", resourceFilter);
  if (dateFrom) params.set("date_from", `${dateFrom}T00:00:00.000Z`);
  if (dateTo) params.set("date_to", `${dateTo}T23:59:59.999Z`);

  const queryString = params.toString();

  const eventsQuery = useQuery({
    queryKey: ["org", queryKeyPrefix, activeOrgId, queryString],
    queryFn: () =>
      apiFetch<AuditEventListResponse>(`${endpoint}?${queryString}`),
    enabled: Boolean(activeOrgId) && enabled,
  });

  const hasActiveFilters = Boolean(
    search.trim() ||
      (!hideActorFilter && actorFilter.trim()) ||
      actionFilter ||
      resourceFilter ||
      dateFrom ||
      dateTo,
  );

  function resetFilters() {
    setSearch("");
    setActorFilter("");
    setActionFilter("");
    setResourceFilter("");
    setDateFrom("");
    setDateTo("");
    setHandoffNotices([]);
    setOffset(0);
  }

  function toggleExpanded(id: string) {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));
  }

  const items = eventsQuery.data?.items ?? [];
  const total = eventsQuery.data?.total ?? 0;
  const rangeStart = total === 0 ? 0 : offset + 1;
  const rangeEnd = Math.min(offset + items.length, total);

  return (
    <Card className="min-w-0">
      <CardHeader className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <CardTitle>{cardTitle}</CardTitle>
            <CardDescription>{cardDescription}</CardDescription>
          </div>
          {hasActiveFilters && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={resetFilters}
            >
              Clear Filters
            </Button>
          )}
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-12">
          <div className="relative min-w-0 sm:col-span-2 lg:col-span-4 xl:col-span-2">
            <Search className="pointer-events-none absolute top-2.5 left-2.5 h-4 w-4 text-slate-400" />
            <Input
              aria-label="Search events"
              placeholder="Search actor, filename, action, ID..."
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setOffset(0);
              }}
              className="pl-8"
            />
          </div>

          {!hideActorFilter && (
            <div className="min-w-0 lg:col-span-4 xl:col-span-2">
              <Input
                aria-label="Filter by actor"
                placeholder="Actor name, email, or 'system'"
                value={actorFilter}
                onChange={(e) => {
                  setActorFilter(e.target.value);
                  setOffset(0);
                }}
              />
            </div>
          )}

          <div
            className={
              hideActorFilter
                ? "min-w-0 lg:col-span-4 xl:col-span-3"
                : "min-w-0 lg:col-span-4 xl:col-span-2"
            }
          >
            <select
              aria-label="Filter by action"
              value={actionFilter}
              onChange={(e) => {
                setActionFilter(e.target.value);
                setOffset(0);
              }}
              className="h-10 w-full rounded-md border border-slate-300 bg-white px-2.5 text-sm text-[#111827] focus:border-[#0F766E] focus:outline-none"
            >
              {effectiveActionOptions.map((opt) => (
                <option key={opt.value || "all"} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div
            className={
              hideActorFilter
                ? "min-w-0 lg:col-span-4 xl:col-span-3"
                : "min-w-0 lg:col-span-6 xl:col-span-2"
            }
          >
            <select
              aria-label="Filter by resource type"
              value={resourceFilter}
              onChange={(e) => {
                setResourceFilter(e.target.value);
                setOffset(0);
              }}
              className="h-10 w-full rounded-md border border-slate-300 bg-white px-2.5 text-sm text-[#111827] focus:border-[#0F766E] focus:outline-none"
            >
              {effectiveResourceOptions.map((opt) => (
                <option key={opt.value || "all"} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className="grid min-w-0 grid-cols-1 gap-2 sm:col-span-2 sm:grid-cols-2 lg:col-span-6 xl:col-span-4">
            <Input
              type="date"
              aria-label="From date"
              title="From date"
              value={dateFrom}
              onChange={(e) => {
                setDateFrom(e.target.value);
                setOffset(0);
              }}
            />
            <Input
              type="date"
              aria-label="To date"
              title="To date"
              value={dateTo}
              onChange={(e) => {
                setDateTo(e.target.value);
                setOffset(0);
              }}
            />
          </div>
        </div>
      </CardHeader>

      <CardContent className="space-y-4">
        {handoffNotices.length > 0 && (
          <Alert variant="info" role="status" aria-label="Filter handoff notes">
            <p className="font-medium">
              Transferred filters from AI Audit Assistant with Audit Log
              differences:
            </p>
            <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs">
              {handoffNotices.map((note) => (
                <li key={note} className="break-words">
                  {note}
                </li>
              ))}
            </ul>
          </Alert>
        )}

        {eventsQuery.isLoading ? (
          <div className="space-y-2 py-4">
            <p className="text-sm text-slate-500">Loading events...</p>
          </div>
        ) : eventsQuery.isError ? (
          <Alert variant="error">
            {eventsQuery.error instanceof ApiError
              ? eventsQuery.error.message
              : "Unable to load events."}
          </Alert>
        ) : items.length === 0 ? (
          <p className="py-4 text-sm text-slate-500">
            {hasActiveFilters
              ? "No events match your current filters."
              : emptyMessage}
          </p>
        ) : (
          <>
            <div className="divide-y divide-slate-100">
              {items.map((ev: AuditEventResponse) => (
                <AuditEventRow
                  key={ev.id}
                  event={ev}
                  isExpanded={Boolean(expandedIds[ev.id])}
                  onToggleExpanded={toggleExpanded}
                />
              ))}
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-100 pt-3 text-xs text-slate-600">
              <span>
                Showing {rangeStart}–{rangeEnd} of {total} event
                {total === 1 ? "" : "s"}
              </span>
              <div className="flex items-center gap-2">
                <select
                  aria-label="Page size"
                  value={limit}
                  onChange={(e) => {
                    setLimit(Number(e.target.value));
                    setOffset(0);
                  }}
                  className="h-8 rounded border border-slate-300 bg-white px-2 text-xs text-[#111827]"
                >
                  <option value={20}>20 / page</option>
                  <option value={50}>50 / page</option>
                  <option value={100}>100 / page</option>
                </select>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={offset === 0}
                  onClick={() => setOffset((prev) => Math.max(0, prev - limit))}
                >
                  Previous
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={offset + limit >= total}
                  onClick={() => setOffset((prev) => prev + limit)}
                >
                  Next
                </Button>
              </div>
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
