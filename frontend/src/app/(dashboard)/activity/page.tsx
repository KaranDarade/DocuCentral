"use client";

import { useQuery } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { OrganizationResponse, OrgRole } from "@/types/api";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { AuditEventFeed } from "@/components/audit/audit-event-feed";

const ROLE_VISIBILITY_COPY: Record<
  OrgRole,
  { title: string; description: string }
> = {
  admin: {
    title: "Admin Visibility (Organization-Wide)",
    description:
      "As an organization Administrator, you can view all member actions, document processing events, reviews, workflow updates, and administrative events.",
  },
  reviewer: {
    title: "Reviewer Visibility (Own + Document & Review Activity)",
    description:
      "As a Reviewer, you see your own actions plus authorized organization document and review events (including document uploads, extractions, reviews, and archived documents). Other members' Knowledge Base queries, workflows, and admin events remain hidden.",
  },
  viewer: {
    title: "Viewer Visibility (Own Activity Only)",
    description:
      "As a Viewer, only actions performed directly by your account are visible here.",
  },
};

export default function ActivityPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);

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
    return <p className="text-sm text-slate-500">Loading workspace...</p>;
  }

  if (orgQuery.isError || !orgQuery.data) {
    return (
      <Alert variant="error">
        {orgQuery.error instanceof ApiError
          ? orgQuery.error.message
          : "Unable to load organization details."}
      </Alert>
    );
  }

  const role: OrgRole = orgQuery.data.role ?? "viewer";
  const scopeInfo = ROLE_VISIBILITY_COPY[role];

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-xl font-semibold text-[#111827]">
            Personal Activity
          </h1>
          <p className="text-sm text-slate-600">
            Role-scoped activity stream enforced on the server for{" "}
            <span className="font-medium text-[#111827]">
              {orgQuery.data.name}
            </span>
            .
          </p>
        </div>
        <Badge variant="outline" className="capitalize">
          Role: {role}
        </Badge>
      </div>

      <Alert variant="info">
        <p className="font-medium text-[#111827]">{scopeInfo.title}</p>
        <p className="mt-0.5 text-xs text-slate-700">{scopeInfo.description}</p>
      </Alert>

      <AuditEventFeed
        endpoint="/api/v1/audit/activity"
        queryKeyPrefix="activity"
        cardTitle="Activity Feed"
        cardDescription="Filter your visible activity by action, resource type, date range, or document filename."
        emptyMessage="No visible activity recorded yet."
        hideActorFilter={role === "viewer"}
      />
    </div>
  );
}
