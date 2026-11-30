"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  MemberResponse,
  OrganizationResponse,
  OrgRole,
} from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";

export default function TeamPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const queryClient = useQueryClient();

  const [email, setEmail] = useState("");
  const [role, setRole] = useState<OrgRole>("reviewer");
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);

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

  const isAdmin = orgQuery.data?.role === "admin";

  async function handleAddMember(e: React.FormEvent) {
    e.preventDefault();
    setErrorMsg(null);
    setSuccessMsg(null);
    try {
      await apiFetch<MemberResponse>("/api/v1/organizations/current/members", {
        method: "POST",
        body: JSON.stringify({ email, role }),
      });
      setEmail("");
      setSuccessMsg("Member added to organization.");
      await queryClient.invalidateQueries({
        queryKey: ["org", "members", activeOrgId],
      });
    } catch (err) {
      setErrorMsg(err instanceof ApiError ? err.message : "Failed to add member.");
    }
  }

  async function handleRoleChange(memberId: string, nextRole: OrgRole) {
    setErrorMsg(null);
    try {
      await apiFetch<MemberResponse>(
        `/api/v1/organizations/current/members/${memberId}`,
        {
          method: "PATCH",
          body: JSON.stringify({ role: nextRole }),
        },
      );
      await queryClient.invalidateQueries({
        queryKey: ["org", "members", activeOrgId],
      });
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError ? err.message : "Failed to update role.",
      );
    }
  }

  async function handleRemove(memberId: string) {
    setErrorMsg(null);
    try {
      await apiFetch(`/api/v1/organizations/current/members/${memberId}`, {
        method: "DELETE",
      });
      await queryClient.invalidateQueries({
        queryKey: ["org", "members", activeOrgId],
      });
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError ? err.message : "Failed to remove member.",
      );
    }
  }

  if (!activeOrgId) {
    return (
      <Alert variant="info">Select or create an organization first.</Alert>
    );
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">Team Members</h1>
        <p className="text-sm text-slate-600">
          Manage organization membership and role-based access control.
        </p>
      </div>

      {errorMsg && <Alert variant="error">{errorMsg}</Alert>}
      {successMsg && <Alert variant="success">{successMsg}</Alert>}

      {isAdmin && (
        <Card>
          <CardHeader>
            <CardTitle>Add Existing User</CardTitle>
            <CardDescription>
              Add a registered DocuCentral user to this organization.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form
              onSubmit={handleAddMember}
              className="flex flex-wrap items-end gap-3"
            >
              <div className="min-w-[220px] flex-1 space-y-1.5">
                <Label htmlFor="invite-email">User Email</Label>
                <Input
                  id="invite-email"
                  type="email"
                  required
                  placeholder="colleague@company.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="invite-role">Role</Label>
                <select
                  id="invite-role"
                  value={role}
                  onChange={(e) => setRole(e.target.value as OrgRole)}
                  className="h-10 rounded-md border border-slate-300 bg-white px-3 text-sm"
                >
                  <option value="admin">Admin</option>
                  <option value="reviewer">Reviewer</option>
                  <option value="viewer">Viewer</option>
                </select>
              </div>
              <Button type="submit">Add Member</Button>
            </form>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Current Members</CardTitle>
        </CardHeader>
        <CardContent>
          {membersQuery.isLoading ? (
            <p className="text-sm text-slate-500">Loading members...</p>
          ) : (membersQuery.data?.length ?? 0) === 0 ? (
            <p className="text-sm text-slate-500">No members found.</p>
          ) : (
            <div className="divide-y divide-slate-100">
              {membersQuery.data!.map((m) => (
                <div
                  key={m.id}
                  className="flex flex-wrap items-center justify-between gap-3 py-3"
                >
                  <div>
                    <p className="text-sm font-medium text-slate-900">
                      {m.full_name}
                    </p>
                    <p className="text-xs text-slate-500">{m.email}</p>
                  </div>
                  <div className="flex items-center gap-2">
                    {isAdmin ? (
                      <>
                        <select
                          aria-label={`Role for ${m.email}`}
                          value={m.role}
                          onChange={(e) =>
                            handleRoleChange(m.id, e.target.value as OrgRole)
                          }
                          className="h-8 rounded-md border border-slate-300 bg-white px-2 text-xs"
                        >
                          <option value="admin">admin</option>
                          <option value="reviewer">reviewer</option>
                          <option value="viewer">viewer</option>
                        </select>
                        <Button
                          variant="outline"
                          size="sm"
                          onClick={() => handleRemove(m.id)}
                        >
                          Remove
                        </Button>
                      </>
                    ) : (
                      <Badge variant="secondary" className="capitalize">
                        {m.role}
                      </Badge>
                    )}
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
