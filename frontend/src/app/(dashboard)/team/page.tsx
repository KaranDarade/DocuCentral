"use client";

import { useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  InviteResponse,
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
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteRole, setInviteRole] = useState<OrgRole>("reviewer");
  const [pendingConflict, setPendingConflict] = useState<{
    email: string;
    role: OrgRole;
  } | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);
  const inviteActionSeqRef = useRef(0);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  const isAdmin = orgQuery.data?.role === "admin";

  const membersQuery = useQuery({
    queryKey: ["org", "members", activeOrgId],
    queryFn: () =>
      apiFetch<MemberResponse[]>("/api/v1/organizations/current/members"),
    enabled: Boolean(activeOrgId) && orgQuery.isSuccess,
  });

  const invitesQuery = useQuery({
    queryKey: ["org", "invites", activeOrgId],
    queryFn: () =>
      apiFetch<InviteResponse[]>("/api/v1/organizations/current/invites"),
    enabled: Boolean(activeOrgId) && orgQuery.isSuccess && isAdmin,
  });

  async function handleSendInvite(e: React.FormEvent) {
    e.preventDefault();
    const seq = ++inviteActionSeqRef.current;
    setErrorMsg(null);
    setSuccessMsg(null);
    setPendingConflict(null);
    try {
      await apiFetch<InviteResponse>("/api/v1/organizations/current/invites", {
        method: "POST",
        body: JSON.stringify({ email: inviteEmail, role: inviteRole }),
      });
      if (seq !== inviteActionSeqRef.current) return;
      setInviteEmail("");
      setSuccessMsg("Invitation created and dispatched.");
      await queryClient.invalidateQueries({
        queryKey: ["org", "invites", activeOrgId],
      });
    } catch (err) {
      if (seq !== inviteActionSeqRef.current) return;
      if (err instanceof ApiError && err.code === "invite_already_pending") {
        setPendingConflict({ email: inviteEmail.trim(), role: inviteRole });
      }
      setErrorMsg(
        err instanceof ApiError ? err.message : "Failed to send invitation.",
      );
    }
  }

  async function handleRevokeAndResend(
    targetEmail: string,
    targetRole: OrgRole,
  ) {
    const seq = ++inviteActionSeqRef.current;
    setErrorMsg(null);
    setSuccessMsg(null);
    try {
      await apiFetch<InviteResponse>("/api/v1/organizations/current/invites", {
        method: "POST",
        body: JSON.stringify({
          email: targetEmail,
          role: targetRole,
          replace_existing: true,
        }),
      });
      if (seq !== inviteActionSeqRef.current) return;
      setPendingConflict(null);
      setInviteEmail("");
      setSuccessMsg(`Replaced pending invitation and dispatched to ${targetEmail}.`);
      await queryClient.invalidateQueries({
        queryKey: ["org", "invites", activeOrgId],
      });
    } catch (err) {
      if (seq !== inviteActionSeqRef.current) return;
      setErrorMsg(
        err instanceof ApiError
          ? err.message
          : "Failed to replace pending invitation.",
      );
    }
  }

  async function handleRevokeInvite(inviteId: string) {
    setErrorMsg(null);
    setSuccessMsg(null);
    try {
      await apiFetch(`/api/v1/organizations/current/invites/${inviteId}`, {
        method: "DELETE",
      });
      await queryClient.invalidateQueries({
        queryKey: ["org", "invites", activeOrgId],
      });
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError ? err.message : "Failed to revoke invitation.",
      );
    }
  }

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
        <h1 className="text-xl font-semibold text-[#111827]">Team Members</h1>
        <p className="text-sm text-slate-600">
          Manage organization membership, email invitations, and RBAC roles.
        </p>
      </div>

      {errorMsg && (
        <Alert variant="error">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span>{errorMsg}</span>
            {pendingConflict && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() =>
                  handleRevokeAndResend(
                    pendingConflict.email,
                    pendingConflict.role,
                  )
                }
              >
                Revoke &amp; Resend
              </Button>
            )}
          </div>
        </Alert>
      )}
      {successMsg && <Alert variant="success">{successMsg}</Alert>}

      {isAdmin && (
        <div className="grid gap-6 lg:grid-cols-2">
          <Card>
            <CardHeader>
              <CardTitle>Send Email Invitation</CardTitle>
              <CardDescription>
                Invite a colleague via time-limited email token.
              </CardDescription>
            </CardHeader>
            <CardContent>
              <form
                onSubmit={handleSendInvite}
                className="flex flex-wrap items-end gap-3"
              >
                <div className="w-full space-y-1.5 sm:w-auto sm:min-w-[200px] sm:flex-1">
                  <Label htmlFor="send-invite-email">Invitee Email</Label>
                  <Input
                    id="send-invite-email"
                    type="email"
                    required
                    placeholder="reviewer@company.com"
                    value={inviteEmail}
                    onChange={(e) => setInviteEmail(e.target.value)}
                  />
                </div>
                <div className="w-full space-y-1.5 sm:w-auto">
                  <Label htmlFor="send-invite-role">Role</Label>
                  <select
                    id="send-invite-role"
                    value={inviteRole}
                    onChange={(e) => setInviteRole(e.target.value as OrgRole)}
                    className="h-10 w-full rounded-md border border-slate-300 bg-white px-3 text-sm sm:w-auto"
                  >
                    <option value="admin">Admin</option>
                    <option value="reviewer">Reviewer</option>
                    <option value="viewer">Viewer</option>
                  </select>
                </div>
                <Button type="submit">Send Invite</Button>
              </form>
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Add Existing User</CardTitle>
              <CardDescription>
                Directly add a registered DocuCentral user to this organization.
              </CardDescription>
            </CardHeader>
            <CardContent>
              <form
                onSubmit={handleAddMember}
                className="flex flex-wrap items-end gap-3"
              >
                <div className="w-full space-y-1.5 sm:w-auto sm:min-w-[200px] sm:flex-1">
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
                <div className="w-full space-y-1.5 sm:w-auto">
                  <Label htmlFor="invite-role">Role</Label>
                  <select
                    id="invite-role"
                    value={role}
                    onChange={(e) => setRole(e.target.value as OrgRole)}
                    className="h-10 w-full rounded-md border border-slate-300 bg-white px-3 text-sm sm:w-auto"
                  >
                    <option value="admin">Admin</option>
                    <option value="reviewer">Reviewer</option>
                    <option value="viewer">Viewer</option>
                  </select>
                </div>
                <Button type="submit" variant="outline">
                  Add Member
                </Button>
              </form>
            </CardContent>
          </Card>
        </div>
      )}

      {isAdmin && (invitesQuery.data?.length ?? 0) > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>Invitations</CardTitle>
          </CardHeader>
          <CardContent>
            <div className="divide-y divide-slate-100">
              {invitesQuery.data!.map((inv) => {
                const derivedStatus =
                  inv.status ??
                  (inv.accepted_at
                    ? "accepted"
                    : inv.revoked_at
                      ? "revoked"
                      : new Date(inv.expires_at).getTime() <= Date.now()
                        ? "expired"
                        : "pending");
                const statusLabel =
                  derivedStatus === "accepted"
                    ? "Accepted"
                    : derivedStatus === "revoked"
                      ? "Revoked"
                      : derivedStatus === "expired"
                        ? "Expired"
                        : "Pending";
                return (
                  <div
                    key={inv.id}
                    className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-sm"
                  >
                    <div className="min-w-0">
                      <p className="truncate font-medium text-[#111827]">
                        {inv.email}
                      </p>
                      <p className="text-xs text-slate-500">
                        Role: {inv.role} ·{" "}
                        {derivedStatus === "expired" ? "Expired " : "Expires "}
                        {new Date(inv.expires_at).toLocaleDateString()}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge
                        variant={
                          derivedStatus === "accepted"
                            ? "success"
                            : derivedStatus === "revoked"
                              ? "warning"
                              : derivedStatus === "expired"
                                ? "outline"
                                : "secondary"
                        }
                      >
                        {statusLabel}
                      </Badge>
                      {derivedStatus === "pending" && (
                        <>
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() =>
                              handleRevokeAndResend(inv.email, inv.role)
                            }
                          >
                            Revoke &amp; Resend
                          </Button>
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => handleRevokeInvite(inv.id)}
                          >
                            Revoke
                          </Button>
                        </>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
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
                  <div className="min-w-0 flex-1">
                    <p className="break-words text-sm font-medium text-[#111827]">
                      {m.full_name}
                    </p>
                    <p className="break-all text-xs text-slate-500">{m.email}</p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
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
