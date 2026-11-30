"use client";

import { useQuery } from "@tanstack/react-query";
import { apiFetch } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  AuditEventResponse,
  MemberResponse,
  OrganizationResponse,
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

export default function OverviewPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  const membersQuery = useQuery({
    queryKey: ["org", "members", activeOrgId],
    queryFn: () =>
      apiFetch<MemberResponse[]>("/api/v1/organizations/current/members"),
    enabled: Boolean(activeOrgId),
  });

  const auditQuery = useQuery({
    queryKey: ["org", "audit", activeOrgId],
    queryFn: () => apiFetch<AuditEventResponse[]>("/api/v1/audit?limit=10"),
    enabled: Boolean(activeOrgId) && orgQuery.data?.role === "admin",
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
      <div>
        <h1 className="text-xl font-semibold text-slate-900">
          Workspace Overview
        </h1>
        <p className="text-sm text-slate-600">
          Enterprise Document Intelligence &amp; AI-Powered Workflow Automation
          Platform — Phase 1 Foundation
        </p>
      </div>

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        <Card>
          <CardHeader>
            <CardDescription>Active Organization</CardDescription>
            <CardTitle>
              {orgQuery.isLoading ? "Loading..." : orgQuery.data?.name ?? "—"}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Slug: <code className="text-slate-700">{orgQuery.data?.slug ?? "—"}</code>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardDescription>Organization Members</CardDescription>
            <CardTitle>
              {membersQuery.isLoading
                ? "Loading..."
                : (membersQuery.data?.length ?? 0)}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Your role:{" "}
            <span className="font-medium capitalize text-slate-700">
              {orgQuery.data?.role ?? "—"}
            </span>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardDescription>Recent Audit Events</CardDescription>
            <CardTitle>
              {orgQuery.data?.role === "admin"
                ? auditQuery.isLoading
                  ? "Loading..."
                  : (auditQuery.data?.length ?? 0)
                : "Admin only"}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Tenant isolation enforced via PostgreSQL RLS
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Platform Foundation Status</CardTitle>
          <CardDescription>
            Capabilities active in Phase 1 versus upcoming phases.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          <div className="flex items-center justify-between border-b border-slate-100 pb-2">
            <span>Authentication, Sessions &amp; Organization RBAC</span>
            <Badge variant="success">Active (Phase 1)</Badge>
          </div>
          <div className="flex items-center justify-between border-b border-slate-100 pb-2">
            <span>PostgreSQL RLS &amp; Background Job Queue</span>
            <Badge variant="success">Active (Phase 1)</Badge>
          </div>
          <div className="flex items-center justify-between border-b border-slate-100 pb-2">
            <span>Document Upload, Preview &amp; Parsing</span>
            <Badge variant="outline">Planned (Phase 2)</Badge>
          </div>
          <div className="flex items-center justify-between">
            <span>AI Extraction, Validation, Human Review &amp; RAG</span>
            <Badge variant="outline">Planned (Phases 3–6)</Badge>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
