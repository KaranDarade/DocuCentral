"use client";

import { useQuery } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { AuditEventResponse, OrganizationResponse } from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";

export default function AuditPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  const isAdmin = orgQuery.data?.role === "admin";

  const auditQuery = useQuery({
    queryKey: ["org", "audit", activeOrgId],
    queryFn: () => apiFetch<AuditEventResponse[]>("/api/v1/audit?limit=50"),
    enabled: Boolean(activeOrgId) && orgQuery.isSuccess && isAdmin,
  });

  if (!activeOrgId) {
    return (
      <Alert variant="info">Select or create an organization first.</Alert>
    );
  }

  if (orgQuery.isSuccess && !isAdmin) {
    return (
      <Alert variant="warning">
        Audit log access is restricted to organization administrators.
      </Alert>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-[#111827]">Audit Log</h1>
        <p className="text-sm text-slate-600">
          Organization-scoped security and administration event history.
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Recent Events</CardTitle>
          <CardDescription>
            Restricted to organization administrators.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {orgQuery.isLoading || auditQuery.isLoading ? (
            <p className="text-sm text-slate-500">Loading audit events...</p>
          ) : auditQuery.isError ? (
            <Alert variant="error">
              {auditQuery.error instanceof ApiError
                ? auditQuery.error.message
                : "Unable to load audit events."}
            </Alert>
          ) : (auditQuery.data?.length ?? 0) === 0 ? (
            <p className="text-sm text-slate-500">
              No audit events recorded yet.
            </p>
          ) : (
            <div className="divide-y divide-slate-100">
              {auditQuery.data!.map((ev) => (
                <div
                  key={ev.id}
                  className="flex flex-wrap items-center justify-between gap-2 py-3 text-sm"
                >
                  <div className="space-y-0.5">
                    <div className="flex items-center gap-2">
                      <Badge variant="secondary">{ev.action}</Badge>
                      <span className="text-xs text-slate-500">
                        {ev.resource_type}
                      </span>
                    </div>
                    {ev.resource_id && (
                      <p className="font-mono text-xs text-slate-500">
                        {ev.resource_id}
                      </p>
                    )}
                  </div>
                  <span className="text-xs text-slate-500">
                    {new Date(ev.created_at).toLocaleString()}
                  </span>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
