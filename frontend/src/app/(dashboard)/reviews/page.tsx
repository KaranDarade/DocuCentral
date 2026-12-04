"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiFetch } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { ReviewQueueItemResponse } from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { buttonVariants } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";

export default function ReviewsPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const [statusFilter, setStatusFilter] = useState("");

  const queueQuery = useQuery({
    queryKey: ["org", "reviews", activeOrgId, statusFilter],
    queryFn: () => {
      const qs = statusFilter
        ? `?status=${encodeURIComponent(statusFilter)}`
        : "";
      return apiFetch<ReviewQueueItemResponse[]>(`/api/v1/reviews${qs}`);
    },
    enabled: Boolean(activeOrgId),
  });

  if (!activeOrgId) {
    return (
      <Alert variant="info">Select or create an organization first.</Alert>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-[#111827]">
            Human Review Queue
          </h1>
          <p className="text-sm text-slate-600">
            Inspect validation discrepancies, verify low-confidence fields, and
            approve ground-truth corrections.
          </p>
        </div>

        <select
          aria-label="Filter review status"
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value)}
          className="h-9 rounded-md border border-slate-300 bg-white px-2.5 text-sm"
        >
          <option value="">All tasks</option>
          <option value="pending">Pending</option>
          <option value="in_progress">In progress</option>
          <option value="approved">Approved</option>
          <option value="rejected">Rejected</option>
        </select>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Review Tasks</CardTitle>
          <CardDescription>
            Ordered by priority and arrival time.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {queueQuery.isLoading ? (
            <p className="text-sm text-slate-500">Loading review queue...</p>
          ) : (queueQuery.data?.length ?? 0) === 0 ? (
            <p className="text-sm text-slate-500">No review tasks match.</p>
          ) : (
            <div className="divide-y divide-slate-100">
              {queueQuery.data!.map((t) => (
                <div
                  key={t.id}
                  className="flex flex-wrap items-center justify-between gap-3 py-3"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <p className="truncate text-sm font-medium text-[#111827]">
                        {t.document_title ?? t.document_id}
                      </p>
                      {t.document_type_slug && (
                        <Badge variant="outline">{t.document_type_slug}</Badge>
                      )}
                    </div>
                    <p className="truncate text-xs text-slate-500">
                      {t.reason}
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <Badge
                      variant={
                        t.status === "approved"
                          ? "success"
                          : t.status === "pending"
                            ? "warning"
                            : "secondary"
                      }
                    >
                      {t.status}
                    </Badge>
                    <Link
                      href={`/reviews/${t.id}`}
                      className={buttonVariants({ size: "sm" })}
                    >
                      Open Workspace
                    </Link>
                  </div>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
