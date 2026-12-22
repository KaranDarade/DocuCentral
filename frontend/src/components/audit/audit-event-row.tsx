"use client";

import Link from "next/link";
import {
  Archive,
  ChevronDown,
  ChevronUp,
  FileText,
  Trash2,
  User as UserIcon,
} from "lucide-react";
import type { AuditEventResponse } from "@/types/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";

export interface AuditEventRowProps {
  event: AuditEventResponse;
  isExpanded: boolean;
  onToggleExpanded: (id: string) => void;
  highlighted?: boolean;
  elementId?: string;
}

export function AuditEventRow({
  event: ev,
  isExpanded,
  onToggleExpanded,
  highlighted = false,
  elementId,
}: AuditEventRowProps) {
  const isPermanentDelete = ev.action === "document.permanently_deleted";
  const isArchived =
    !isPermanentDelete &&
    (Boolean(ev.document_is_archived) || ev.action === "document.archived");

  return (
    <div
      id={elementId}
      data-highlighted={highlighted ? "true" : undefined}
      className={
        highlighted
          ? "rounded-md border border-[#0F766E]/50 bg-teal-50/40 px-3 py-3.5 text-sm transition-colors"
          : "py-3.5 text-sm"
      }
    >
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <span className="min-w-0 font-medium break-words [overflow-wrap:anywhere] text-[#111827]">
              {ev.summary}
            </span>
            <Badge variant="secondary" className="max-w-full break-all">
              {ev.action}
            </Badge>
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

          <div className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-600">
            <span className="inline-flex min-w-0 max-w-full flex-wrap items-center gap-1">
              <UserIcon className="h-3.5 w-3.5 shrink-0 text-slate-400" />
              <span className="font-medium [overflow-wrap:anywhere] text-slate-700">
                {ev.actor_name}
              </span>
              {ev.actor_email && (
                <span className="[overflow-wrap:anywhere] text-slate-500">
                  ({ev.actor_email})
                </span>
              )}
            </span>

            {ev.document_filename && (
              <span className="inline-flex min-w-0 max-w-full items-center gap-1">
                <FileText className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                {ev.document_id && !isArchived && !isPermanentDelete ? (
                  <Link
                    href={`/documents/${ev.document_id}`}
                    className="min-w-0 font-medium [overflow-wrap:anywhere] text-[#0F766E] hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0F766E]"
                  >
                    {ev.document_filename}
                  </Link>
                ) : (
                  <span className="min-w-0 font-medium [overflow-wrap:anywhere] text-slate-700">
                    {ev.document_filename}
                  </span>
                )}
              </span>
            )}

            <span className="text-slate-500">Resource: {ev.resource_type}</span>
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
            onClick={() => onToggleExpanded(ev.id)}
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
              <span className="font-medium text-slate-500">Event ID:</span>{" "}
              <span className="font-mono break-all">{ev.id}</span>
            </div>
            <div>
              <span className="font-medium text-slate-500">Resource ID:</span>{" "}
              <span className="font-mono break-all">
                {ev.resource_id ?? "—"}
              </span>
            </div>
            <div>
              <span className="font-medium text-slate-500">Actor ID:</span>{" "}
              <span className="font-mono break-all">
                {ev.actor_user_id ?? "System Worker"}
              </span>
            </div>
            {ev.document_id && (
              <div>
                <span className="font-medium text-slate-500">Document ID:</span>{" "}
                <span className="font-mono break-all">{ev.document_id}</span>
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
}
