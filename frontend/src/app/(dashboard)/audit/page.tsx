"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { OrganizationResponse } from "@/types/api";
import { Alert } from "@/components/ui/alert";
import { AuditEventFeed } from "@/components/audit/audit-event-feed";

export default function AuditPage() {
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

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-[#111827]">Audit Log</h1>
        <p className="text-sm text-slate-600">
          Immutable, organization-scoped security and compliance event log with
          sanitized metadata.
        </p>
      </div>

      <AuditEventFeed
        endpoint="/api/v1/audit/events"
        queryKeyPrefix="audit-events"
        cardTitle="Organization Audit Events"
        cardDescription="Filter by actor, action, resource type, date range, or search by filename and actor identity."
        emptyMessage="No audit events recorded yet."
      />
    </div>
  );
}
