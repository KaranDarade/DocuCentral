"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { apiFetch } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  AIOpsSummaryResponse,
  DocumentListResponse,
  MemberResponse,
  OrganizationResponse,
  ReviewQueueItemResponse,
} from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Alert } from "@/components/ui/alert";
import { buttonVariants } from "@/components/ui/button";

export default function OverviewPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  const docsQuery = useQuery({
    queryKey: ["org", "documents", activeOrgId, "recent"],
    queryFn: () => apiFetch<DocumentListResponse>("/api/v1/documents?limit=5"),
    enabled: Boolean(activeOrgId) && orgQuery.isSuccess,
  });

  const reviewsQuery = useQuery({
    queryKey: ["org", "reviews", activeOrgId, "pending"],
    queryFn: () =>
      apiFetch<ReviewQueueItemResponse[]>("/api/v1/reviews?status=pending"),
    enabled: Boolean(activeOrgId) && orgQuery.isSuccess,
  });

  const membersQuery = useQuery({
    queryKey: ["org", "members", activeOrgId],
    queryFn: () =>
      apiFetch<MemberResponse[]>("/api/v1/organizations/current/members"),
    enabled: Boolean(activeOrgId) && orgQuery.isSuccess,
  });

  const opsQuery = useQuery({
    queryKey: ["org", "ai-ops", activeOrgId],
    queryFn: () => apiFetch<AIOpsSummaryResponse>("/api/v1/ai-ops/summary"),
    enabled: Boolean(activeOrgId) && orgQuery.isSuccess,
  });

  if (!activeOrgId) {
    return (
      <Alert variant="info">
        Create or select an organization above to initialize your DocuCentral
        workspace.
      </Alert>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-[#111827]">
            Workspace Overview
          </h1>
          <p className="text-sm text-slate-600">
            Enterprise Document Intelligence, Verification, Knowledge RAG &amp;
            Workflow Automation
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Link href="/documents" className={buttonVariants({ size: "sm" })}>
            Upload Document
          </Link>
          <Link
            href="/chat"
            className={buttonVariants({ variant: "outline", size: "sm" })}
          >
            Ask Knowledge Base
          </Link>
        </div>
      </div>

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Card>
          <CardHeader>
            <CardDescription>Documents Indexed</CardDescription>
            <CardTitle>
              {docsQuery.isLoading ? "..." : (docsQuery.data?.total ?? 0)}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Org:{" "}
            <span className="font-medium text-[#111827]">
              {orgQuery.data?.name ?? "—"}
            </span>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardDescription>Pending Human Reviews</CardDescription>
            <CardTitle>
              {reviewsQuery.isLoading ? "..." : (reviewsQuery.data?.length ?? 0)}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Low-confidence or validation checks
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardDescription>AI Pipeline Runs</CardDescription>
            <CardTitle>
              {opsQuery.isLoading ? "..." : (opsQuery.data?.total_ai_runs ?? 0)}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Avg latency:{" "}
            {opsQuery.data ? `${opsQuery.data.avg_latency_ms} ms` : "—"}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardDescription>Organization Members</CardDescription>
            <CardTitle>
              {membersQuery.isLoading ? "..." : (membersQuery.data?.length ?? 0)}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Your role:{" "}
            <span className="font-medium capitalize text-[#111827]">
              {orgQuery.data?.role ?? "—"}
            </span>
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <Card className="min-w-0">
          <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2">
            <div className="min-w-0">
              <CardTitle>Recent Documents</CardTitle>
              <CardDescription>Latest uploads and processing state.</CardDescription>
            </div>
            <Link
              href="/documents"
              className="shrink-0 text-xs font-medium text-[#0F766E] hover:underline"
            >
              View all
            </Link>
          </CardHeader>
          <CardContent className="min-w-0">
            {docsQuery.isLoading ? (
              <p className="text-sm text-slate-500">Loading documents...</p>
            ) : (docsQuery.data?.items.length ?? 0) === 0 ? (
              <p className="text-sm text-slate-500">
                No documents uploaded yet. Upload a PDF, Office doc, or image to
                begin.
              </p>
            ) : (
              <div className="divide-y divide-slate-100">
                {docsQuery.data!.items.map((d) => (
                  <Link
                    key={d.id}
                    href={`/documents/${d.id}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded px-1 py-2.5 text-sm hover:bg-slate-50 sm:flex-nowrap"
                  >
                    <div className="min-w-0 flex-1 pr-2">
                      <p className="truncate font-medium text-[#111827]">
                        {d.title}
                      </p>
                      <p className="text-xs text-slate-500">
                        {d.document_type_slug ?? d.mime_type}
                      </p>
                    </div>
                    <Badge
                      variant={
                        d.status === "approved" || d.status === "validated"
                          ? "success"
                          : d.status === "needs_review"
                            ? "warning"
                            : "secondary"
                      }
                    >
                      {d.status}
                    </Badge>
                  </Link>
                ))}
              </div>
            )}
          </CardContent>
        </Card>

        <Card className="min-w-0">
          <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2">
            <div className="min-w-0">
              <CardTitle>Review Queue</CardTitle>
              <CardDescription>
                Documents awaiting human verification.
              </CardDescription>
            </div>
            <Link
              href="/reviews"
              className="shrink-0 text-xs font-medium text-[#0F766E] hover:underline"
            >
              Open queue
            </Link>
          </CardHeader>
          <CardContent className="min-w-0">
            {reviewsQuery.isLoading ? (
              <p className="text-sm text-slate-500">Loading review queue...</p>
            ) : (reviewsQuery.data?.length ?? 0) === 0 ? (
              <p className="text-sm text-slate-500">
                No pending human reviews right now.
              </p>
            ) : (
              <div className="divide-y divide-slate-100">
                {reviewsQuery.data!.slice(0, 5).map((r) => (
                  <Link
                    key={r.id}
                    href={`/reviews/${r.id}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded px-1 py-2.5 text-sm hover:bg-slate-50 sm:flex-nowrap"
                  >
                    <div className="min-w-0 flex-1 pr-2">
                      <p className="truncate font-medium text-[#111827]">
                        {r.document_title ?? r.document_id}
                      </p>
                      <p className="truncate text-xs text-slate-500">
                        {r.reason}
                      </p>
                    </div>
                    <Badge variant="warning" className="shrink-0">
                      Review
                    </Badge>
                  </Link>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
