"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Archive,
  ChevronDown,
  ChevronUp,
  FileText,
  Search,
  Trash2,
  User as UserIcon,
} from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { AuditEventListResponse, AuditEventResponse } from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

interface AuditEventFeedProps {
  endpoint: string;
  queryKeyPrefix: string;
  cardTitle: string;
  cardDescription: string;
  emptyMessage: string;
  enabled?: boolean;
  hideActorFilter?: boolean;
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
];

export function AuditEventFeed({
  endpoint,
  queryKeyPrefix,
  cardTitle,
  cardDescription,
  emptyMessage,
  enabled = true,
  hideActorFilter = false,
}: AuditEventFeedProps) {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);

  const [search, setSearch] = useState("");
  const [actorFilter, setActorFilter] = useState("");
  const [actionFilter, setActionFilter] = useState("");
  const [resourceFilter, setResourceFilter] = useState("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [limit, setLimit] = useState(20);
  const [offset, setOffset] = useState(0);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});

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
    <Card>
      <CardHeader className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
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

        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-12">
          <div className="relative sm:col-span-2 lg:col-span-4">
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
            <div className="lg:col-span-2">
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

          <div className={hideActorFilter ? "lg:col-span-3" : "lg:col-span-2"}>
            <select
              aria-label="Filter by action"
              value={actionFilter}
              onChange={(e) => {
                setActionFilter(e.target.value);
                setOffset(0);
              }}
              className="h-10 w-full rounded-md border border-slate-300 bg-white px-2.5 text-sm text-[#111827] focus:border-[#0F766E] focus:outline-none"
            >
              {ACTION_OPTIONS.map((opt) => (
                <option key={opt.value || "all"} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className={hideActorFilter ? "lg:col-span-3" : "lg:col-span-2"}>
            <select
              aria-label="Filter by resource type"
              value={resourceFilter}
              onChange={(e) => {
                setResourceFilter(e.target.value);
                setOffset(0);
              }}
              className="h-10 w-full rounded-md border border-slate-300 bg-white px-2.5 text-sm text-[#111827] focus:border-[#0F766E] focus:outline-none"
            >
              {RESOURCE_OPTIONS.map((opt) => (
                <option key={opt.value || "all"} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className="grid grid-cols-2 gap-2 sm:col-span-2 lg:col-span-2">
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
              {items.map((ev: AuditEventResponse) => {
                const isExpanded = Boolean(expandedIds[ev.id]);
                const isPermanentDelete =
                  ev.action === "document.permanently_deleted";
                const isArchived =
                  !isPermanentDelete &&
                  (Boolean(ev.document_is_archived) ||
                    ev.action === "document.archived");

                return (
                  <div key={ev.id} className="py-3.5 text-sm">
                    <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
                      <div className="min-w-0 flex-1 space-y-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-medium text-[#111827]">
                            {ev.summary}
                          </span>
                          <Badge variant="secondary">{ev.action}</Badge>
                          {isPermanentDelete && (
                            <Badge
                              variant="warning"
                              className="border-rose-200 bg-rose-50 text-rose-700"
                            >
                              <Trash2 className="mr-1 h-3 w-3" />
                              Permanently Deleted
                            </Badge>
                          )}
                          {isArchived && (
                            <Badge variant="warning">
                              <Archive className="mr-1 h-3 w-3" />
                              Archived
                            </Badge>
                          )}
                        </div>

                        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-600">
                          <span className="inline-flex items-center gap-1">
                            <UserIcon className="h-3.5 w-3.5 text-slate-400" />
                            <span className="font-medium text-slate-700">
                              {ev.actor_name}
                            </span>
                            {ev.actor_email && (
                              <span className="text-slate-500">
                                ({ev.actor_email})
                              </span>
                            )}
                          </span>

                          {ev.document_filename && (
                            <span className="inline-flex items-center gap-1">
                              <FileText className="h-3.5 w-3.5 text-slate-400" />
                              {ev.document_id && !isArchived && !isPermanentDelete ? (
                                <Link
                                  href={`/documents/${ev.document_id}`}
                                  className="font-medium text-[#0F766E] hover:underline"
                                >
                                  {ev.document_filename}
                                </Link>
                              ) : (
                                <span className="font-medium text-slate-700">
                                  {ev.document_filename}
                                </span>
                              )}
                            </span>
                          )}

                          <span className="text-slate-500">
                            Resource: {ev.resource_type}
                          </span>
                        </div>
                      </div>

                      <div className="flex shrink-0 items-center gap-2">
                        <span className="text-xs text-slate-500">
                          {new Date(ev.created_at).toLocaleString()}
                        </span>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          aria-expanded={isExpanded}
                          onClick={() => toggleExpanded(ev.id)}
                          className="h-7 px-2 text-xs"
                        >
                          {isExpanded ? (
                            <>
                              Hide Details
                              <ChevronUp className="ml-1 h-3.5 w-3.5" />
                            </>
                          ) : (
                            <>
                              Details
                              <ChevronDown className="ml-1 h-3.5 w-3.5" />
                            </>
                          )}
                        </Button>
                      </div>
                    </div>

                    {isExpanded && (
                      <div className="mt-2.5 rounded-md border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700">
                        <div className="grid gap-2 sm:grid-cols-2">
                          <div>
                            <span className="font-medium text-slate-500">
                              Event ID:
                            </span>{" "}
                            <span className="font-mono break-all">{ev.id}</span>
                          </div>
                          <div>
                            <span className="font-medium text-slate-500">
                              Resource ID:
                            </span>{" "}
                            <span className="font-mono break-all">
                              {ev.resource_id ?? "—"}
                            </span>
                          </div>
                          <div>
                            <span className="font-medium text-slate-500">
                              Actor ID:
                            </span>{" "}
                            <span className="font-mono break-all">
                              {ev.actor_user_id ?? "System Worker"}
                            </span>
                          </div>
                          {ev.document_id && (
                            <div>
                              <span className="font-medium text-slate-500">
                                Document ID:
                              </span>{" "}
                              <span className="font-mono break-all">
                                {ev.document_id}
                              </span>
                            </div>
                          )}
                        </div>

                        <div className="mt-2.5">
                          <p className="mb-1 font-medium text-slate-500">
                            Sanitized Metadata
                          </p>
                          {Object.keys(ev.metadata_json ?? {}).length === 0 ? (
                            <p className="text-slate-500 italic">
                              No additional sanitized metadata recorded.
                            </p>
                          ) : (
                            <pre className="overflow-x-auto rounded border border-slate-200 bg-white p-2 font-mono text-[11px] text-slate-800">
                              {JSON.stringify(ev.metadata_json, null, 2)}
                            </pre>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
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
