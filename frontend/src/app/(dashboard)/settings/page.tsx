"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import { clearTabSession } from "@/lib/tab-session";
import type {
  AuthResponse,
  DocumentTypeResponse,
  OrganizationResponse,
  OrgLifecycleStatusResponse,
  SessionResponse,
} from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { PasswordInput } from "@/components/ui/password-input";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";

export default function SettingsPage() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const { activeOrgId, setActiveOrgId } = useOrgStore();
  const [nameOverride, setNameOverride] = useState<string | null>(null);
  const [fullNameOverride, setFullNameOverride] = useState<string | null>(null);
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [loggingOutAll, setLoggingOutAll] = useState(false);
  const [changingPassword, setChangingPassword] = useState(false);
  const [docTypeSlug, setDocTypeSlug] = useState("");
  const [docTypeName, setDocTypeName] = useState("");
  const [docTypeDescription, setDocTypeDescription] = useState("");
  const [docTypeFieldsJson, setDocTypeFieldsJson] = useState(
    '[{"key":"reference_number","label":"Reference Number","type":"string"}]',
  );
  const [creatingDocType, setCreatingDocType] = useState(false);
  const [editingDocTypeId, setEditingDocTypeId] = useState<string | null>(null);
  const [editDocTypeName, setEditDocTypeName] = useState("");
  const [editDocTypeDescription, setEditDocTypeDescription] = useState("");
  const [editDocTypeFieldsJson, setEditDocTypeFieldsJson] = useState("[]");
  const [editDocTypeActive, setEditDocTypeActive] = useState(true);
  const [savingDocType, setSavingDocType] = useState(false);
  const [savingOrg, setSavingOrg] = useState(false);

  // Organization lifecycle (Danger Zone deactivation & restore) state
  const [deactivateName, setDeactivateName] = useState("");
  const [deactivateSlug, setDeactivateSlug] = useState("");
  const [deactivatePassword, setDeactivatePassword] = useState("");
  const [deactivateReason, setDeactivateReason] = useState("");
  const [deactivating, setDeactivating] = useState(false);
  const [drainingOrg, setDrainingOrg] = useState<OrgLifecycleStatusResponse | null>(null);
  const [restoreTargetId, setRestoreTargetId] = useState<string | null>(null);
  const [restorePassword, setRestorePassword] = useState("");
  const [restoringId, setRestoringId] = useState<string | null>(null);

  const BUILTIN_DOC_TYPE_SLUGS = new Set([
    "invoice",
    "contract",
    "receipt",
    "general_document",
  ]);

  const authQuery = useQuery({
    queryKey: ["auth", "me"],
    queryFn: () => apiFetch<AuthResponse>("/api/v1/auth/me"),
  });

  const sessionsQuery = useQuery({
    queryKey: ["auth", "sessions"],
    queryFn: () => apiFetch<SessionResponse[]>("/api/v1/auth/sessions"),
  });

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  const docTypesQuery = useQuery({
    queryKey: ["org", "document-types", activeOrgId],
    queryFn: () => apiFetch<DocumentTypeResponse[]>("/api/v1/document-types"),
    enabled: Boolean(activeOrgId),
  });

  const deactivatedOrgsQuery = useQuery({
    queryKey: ["orgs", "deactivated"],
    queryFn: () =>
      apiFetch<OrgLifecycleStatusResponse[]>("/api/v1/organizations/deactivated"),
    enabled: authQuery.isSuccess,
  });

  const deactivatedOrgs = Array.isArray(deactivatedOrgsQuery.data)
    ? deactivatedOrgsQuery.data
    : [];

  const currentOrgName = nameOverride ?? orgQuery.data?.name ?? "";
  const currentFullName = fullNameOverride ?? authQuery.data?.user.full_name ?? "";
  const isAdmin = orgQuery.data?.role === "admin";
  const orgNameTrimmed = currentOrgName.trim();
  const orgNameChanged =
    orgNameTrimmed.length >= 2 &&
    orgNameTrimmed !== (orgQuery.data?.name ?? "").trim();
  const deactivateConfirmationValid = Boolean(
    orgQuery.data &&
      deactivateName.trim() === orgQuery.data.name &&
      deactivateSlug.trim() === orgQuery.data.slug &&
      deactivatePassword.length > 0,
  );

  async function handleSaveProfile(e: React.FormEvent) {
    e.preventDefault();
    setMsg(null);
    setErr(null);
    try {
      await apiFetch<AuthResponse>("/api/v1/auth/me", {
        method: "PATCH",
        body: JSON.stringify({ full_name: currentFullName }),
      });
      setFullNameOverride(null);
      setMsg("Profile updated.");
      await queryClient.invalidateQueries({ queryKey: ["auth", "me"] });
    } catch (error) {
      setErr(
        error instanceof ApiError ? error.message : "Unable to update profile.",
      );
    }
  }

  async function handleChangePassword(e: React.FormEvent) {
    e.preventDefault();
    setMsg(null);
    setErr(null);
    setChangingPassword(true);
    try {
      const res = await apiFetch<{ message: string }>(
        "/api/v1/auth/change-password",
        {
          method: "POST",
          body: JSON.stringify({
            current_password: currentPassword,
            new_password: newPassword,
          }),
        },
      );
      setCurrentPassword("");
      setNewPassword("");
      setMsg(res.message);
      await queryClient.invalidateQueries({ queryKey: ["auth", "sessions"] });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to change password.",
      );
    } finally {
      setChangingPassword(false);
    }
  }

  async function handleRevokeSession(sessionId: string, isCurrent: boolean) {
    setMsg(null);
    setErr(null);
    try {
      await apiFetch(`/api/v1/auth/sessions/${sessionId}`, {
        method: "DELETE",
      });
      if (isCurrent) {
        clearTabSession();
        setActiveOrgId(null);
        queryClient.clear();
        router.replace("/login");
        return;
      }
      setMsg("Session revoked.");
      await queryClient.invalidateQueries({ queryKey: ["auth", "sessions"] });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to revoke session.",
      );
    }
  }

  async function handleSaveOrg(e: React.FormEvent) {
    e.preventDefault();
    if (!orgNameChanged || savingOrg) return;
    setMsg(null);
    setErr(null);
    setSavingOrg(true);
    try {
      await apiFetch<OrganizationResponse>("/api/v1/organizations/current", {
        method: "PATCH",
        body: JSON.stringify({ name: orgNameTrimmed }),
      });
      setNameOverride(null);
      setMsg("Organization settings updated.");
      await queryClient.invalidateQueries({ queryKey: ["organizations"] });
      await queryClient.invalidateQueries({ queryKey: ["org"] });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to update organization.",
      );
    } finally {
      setSavingOrg(false);
    }
  }

  function removeOrgFromActiveCache(targetOrgId: string) {
    const existing = queryClient.getQueryData<OrganizationResponse[]>([
      "organizations",
    ]);
    if (Array.isArray(existing)) {
      const remaining = existing.filter((o) => o.id !== targetOrgId);
      queryClient.setQueryData(["organizations"], remaining);
      if (activeOrgId === targetOrgId) {
        setActiveOrgId(remaining[0]?.id ?? null);
      }
      return;
    }
    if (activeOrgId === targetOrgId) {
      setActiveOrgId(null);
    }
  }

  function addRestoredOrgToActiveCache(restored: OrganizationResponse) {
    const existing = queryClient.getQueryData<OrganizationResponse[]>([
      "organizations",
    ]);
    if (Array.isArray(existing)) {
      const next = existing.some((o) => o.id === restored.id)
        ? existing.map((o) => (o.id === restored.id ? restored : o))
        : [...existing, restored];
      queryClient.setQueryData(["organizations"], next);
    }
    setActiveOrgId(restored.id);
  }

  async function refreshLifecycleQueries() {
    await queryClient.invalidateQueries({ queryKey: ["auth", "me"] });
    await queryClient.invalidateQueries({ queryKey: ["organizations"] });
    await queryClient.invalidateQueries({ queryKey: ["org"] });
    await queryClient.invalidateQueries({ queryKey: ["orgs", "deactivated"] });
  }

  async function submitDeactivate(targetOrgId: string) {
    if (deactivating) return;
    setMsg(null);
    setErr(null);
    setDeactivating(true);
    try {
      const res = await apiFetch<OrgLifecycleStatusResponse>(
        `/api/v1/organizations/${targetOrgId}/deactivate`,
        {
          method: "POST",
          body: JSON.stringify({
            confirm_name: deactivateName.trim(),
            confirm_slug: deactivateSlug.trim(),
            current_password: deactivatePassword,
            reason: deactivateReason.trim() || null,
          }),
        },
      );
      setDrainingOrg(null);
      setDeactivateName("");
      setDeactivateSlug("");
      setDeactivatePassword("");
      setDeactivateReason("");
      removeOrgFromActiveCache(res.id);
      setMsg(
        `Organization "${res.name}" (${res.slug}) has been deactivated. Historical documents, workflows, and audit records are preserved.`,
      );
      await refreshLifecycleQueries();
    } catch (error) {
      if (
        error instanceof ApiError &&
        error.status === 409 &&
        error.code === "org_deactivation_draining"
      ) {
        try {
          const snap = await apiFetch<OrgLifecycleStatusResponse>(
            `/api/v1/organizations/${targetOrgId}/lifecycle`,
          );
          setDrainingOrg(snap);
        } catch {
          // fallback if status fetch fails
        }
        removeOrgFromActiveCache(targetOrgId);
        setErr(error.message);
        await refreshLifecycleQueries();
      } else {
        setErr(
          error instanceof ApiError
            ? error.message
            : "Unable to deactivate organization.",
        );
      }
    } finally {
      setDeactivating(false);
    }
  }

  async function handleDeactivateOrg(e: React.FormEvent) {
    e.preventDefault();
    const targetId = drainingOrg?.id ?? orgQuery.data?.id ?? activeOrgId;
    if (!targetId) return;
    await submitDeactivate(targetId);
  }

  async function handleCheckDrainStatus(orgId: string) {
    setErr(null);
    try {
      const snap = await apiFetch<OrgLifecycleStatusResponse>(
        `/api/v1/organizations/${orgId}/lifecycle`,
      );
      setDrainingOrg(snap.lifecycle_status === "deactivating" ? snap : null);
      await queryClient.invalidateQueries({ queryKey: ["orgs", "deactivated"] });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to inspect organization lifecycle status.",
      );
    }
  }

  async function handleRestoreOrg(e: React.FormEvent, orgId: string) {
    e.preventDefault();
    if (restoringId || !restorePassword) return;
    setMsg(null);
    setErr(null);
    setRestoringId(orgId);
    try {
      const restored = await apiFetch<OrganizationResponse>(
        `/api/v1/organizations/${orgId}/restore`,
        {
          method: "POST",
          body: JSON.stringify({ current_password: restorePassword }),
        },
      );
      setRestoreTargetId(null);
      setRestorePassword("");
      setDrainingOrg(null);
      addRestoredOrgToActiveCache(restored);
      setMsg(`Organization "${restored.name}" (${restored.slug}) restored and active.`);
      await refreshLifecycleQueries();
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to restore organization.",
      );
    } finally {
      setRestoringId(null);
    }
  }

  async function handleCreateDocType(e: React.FormEvent) {
    e.preventDefault();
    setMsg(null);
    setErr(null);
    let parsedSchema: Record<string, unknown>[];
    try {
      const candidate = JSON.parse(docTypeFieldsJson) as unknown;
      if (!Array.isArray(candidate)) {
        throw new Error("Field schema must be a JSON array.");
      }
      parsedSchema = candidate as Record<string, unknown>[];
    } catch (error) {
      setErr(
        error instanceof Error
          ? error.message
          : "Invalid JSON in field schema.",
      );
      return;
    }

    setCreatingDocType(true);
    try {
      await apiFetch<DocumentTypeResponse>("/api/v1/document-types", {
        method: "POST",
        body: JSON.stringify({
          slug: docTypeSlug.trim().toLowerCase(),
          name: docTypeName.trim(),
          description: docTypeDescription.trim(),
          field_schema: parsedSchema,
          validation_rules: [],
        }),
      });
      setDocTypeSlug("");
      setDocTypeName("");
      setDocTypeDescription("");
      setMsg("Custom document type created.");
      await queryClient.invalidateQueries({
        queryKey: ["org", "document-types", activeOrgId],
      });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to create document type.",
      );
    } finally {
      setCreatingDocType(false);
    }
  }

  function startEditDocType(dt: DocumentTypeResponse) {
    setMsg(null);
    setErr(null);
    setEditingDocTypeId(dt.id);
    setEditDocTypeName(dt.name);
    setEditDocTypeDescription(dt.description || "");
    setEditDocTypeFieldsJson(JSON.stringify(dt.field_schema, null, 2));
    setEditDocTypeActive(dt.is_active);
  }

  async function handleSaveDocType(
    e: React.FormEvent,
    dt: DocumentTypeResponse,
  ) {
    e.preventDefault();
    setMsg(null);
    setErr(null);
    let parsedSchema: Record<string, unknown>[];
    try {
      const candidate = JSON.parse(editDocTypeFieldsJson) as unknown;
      if (!Array.isArray(candidate)) {
        throw new Error("Field schema must be a JSON array.");
      }
      parsedSchema = candidate as Record<string, unknown>[];
    } catch (error) {
      setErr(
        error instanceof Error
          ? error.message
          : "Invalid JSON in field schema.",
      );
      return;
    }

    setSavingDocType(true);
    try {
      await apiFetch<DocumentTypeResponse>(`/api/v1/document-types/${dt.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: editDocTypeName.trim(),
          description: editDocTypeDescription.trim(),
          field_schema: parsedSchema,
          is_active: editDocTypeActive,
        }),
      });
      setEditingDocTypeId(null);
      setMsg("Document type updated.");
      await queryClient.invalidateQueries({
        queryKey: ["org", "document-types", activeOrgId],
      });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to update document type.",
      );
    } finally {
      setSavingDocType(false);
    }
  }

  async function handleLogoutAll() {
    setMsg(null);
    setErr(null);
    setLoggingOutAll(true);
    try {
      await apiFetch("/api/v1/auth/logout-all", { method: "POST" });
      clearTabSession();
      setActiveOrgId(null);
      queryClient.clear();
      router.replace("/login");
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        clearTabSession();
        setActiveOrgId(null);
        queryClient.clear();
        router.replace("/login");
        return;
      }
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to revoke sessions. Please try again.",
      );
    } finally {
      setLoggingOutAll(false);
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-[#111827]">Settings</h1>
        <p className="text-sm text-slate-600">
          Account profile, password security, active sessions, and organization
          configuration.
        </p>
      </div>

      {msg && <Alert variant="success">{msg}</Alert>}
      {err && <Alert variant="error">{err}</Alert>}

      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Account Profile</CardTitle>
            <CardDescription>
              Update your display name across DocuCentral workspaces.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleSaveProfile} className="space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="user-email">Email</Label>
                <Input
                  id="user-email"
                  value={authQuery.data?.user.email ?? ""}
                  disabled
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="user-full-name">Full Name</Label>
                <Input
                  id="user-full-name"
                  value={currentFullName}
                  onChange={(e) => setFullNameOverride(e.target.value)}
                  required
                  minLength={2}
                />
              </div>
              <Button type="submit">Update Profile</Button>
            </form>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Change Password</CardTitle>
            <CardDescription>
              Updating your password revokes all other active sessions.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleChangePassword} className="space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="current-password">Current Password</Label>
                <PasswordInput
                  id="current-password"
                  value={currentPassword}
                  onChange={(e) => setCurrentPassword(e.target.value)}
                  required
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="new-password">New Password</Label>
                <PasswordInput
                  id="new-password"
                  value={newPassword}
                  onChange={(e) => setNewPassword(e.target.value)}
                  required
                  minLength={10}
                />
              </div>
              <Button type="submit" disabled={changingPassword}>
                {changingPassword ? "Updating..." : "Update Password"}
              </Button>
            </form>
          </CardContent>
        </Card>
      </div>

      {activeOrgId && (
        <Card>
          <CardHeader>
            <CardTitle>Organization Profile</CardTitle>
            <CardDescription>
              Only organization administrators can modify organization details.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={handleSaveOrg} className="max-w-md space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="org-name">Organization Name</Label>
                <Input
                  id="org-name"
                  value={currentOrgName}
                  disabled={!isAdmin}
                  onChange={(e) => setNameOverride(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="org-slug">Organization Slug</Label>
                <Input
                  id="org-slug"
                  value={orgQuery.data?.slug ?? ""}
                  disabled
                  readOnly
                />
                <p className="text-xs text-slate-500">
                  Stable unique identifier (preserved across renames).
                </p>
              </div>
              {isAdmin && (
                <Button
                  type="submit"
                  disabled={savingOrg || !orgNameChanged}
                >
                  {savingOrg ? "Saving..." : "Save Changes"}
                </Button>
              )}
            </form>
          </CardContent>
        </Card>
      )}

      {activeOrgId && (
        <Card>
          <CardHeader>
            <CardTitle>Document Types &amp; Extraction Schemas</CardTitle>
            <CardDescription>
              Configured document classes and structured field schemas for this
              organization. Admins can add custom document types.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="divide-y divide-slate-100">
              {(docTypesQuery.data ?? []).map((dt) => {
                const isBuiltIn = BUILTIN_DOC_TYPE_SLUGS.has(dt.slug);
                const isEditing = editingDocTypeId === dt.id;
                return (
                  <div key={dt.id} className="py-2.5 text-sm space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="min-w-0">
                        <p className="font-medium text-[#111827]">
                          {dt.name}{" "}
                          <span className="font-mono text-xs text-slate-500">
                            ({dt.slug})
                          </span>
                        </p>
                        <p className="text-xs text-slate-500">
                          {dt.description || "Custom document schema"} ·{" "}
                          {dt.field_schema.length} fields
                        </p>
                      </div>
                      <div className="flex flex-wrap items-center gap-2 shrink-0">
                        <Badge variant="outline">
                          {isBuiltIn ? "Built-in" : "Custom"}
                        </Badge>
                        <Badge variant={dt.is_active ? "success" : "secondary"}>
                          {dt.is_active ? "Active" : "Inactive"}
                        </Badge>
                        {isAdmin && !isBuiltIn && (
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() =>
                              isEditing
                                ? setEditingDocTypeId(null)
                                : startEditDocType(dt)
                            }
                          >
                            {isEditing ? "Cancel" : "Edit"}
                          </Button>
                        )}
                      </div>
                    </div>

                    {isAdmin && !isBuiltIn && isEditing && (
                      <form
                        onSubmit={(e) => handleSaveDocType(e, dt)}
                        className="space-y-3 rounded-md border border-slate-200 bg-slate-50 p-3"
                      >
                        <div className="grid gap-3 sm:grid-cols-2">
                          <div className="space-y-1">
                            <Label htmlFor={`edit-dt-name-${dt.id}`}>
                              Display Name
                            </Label>
                            <Input
                              id={`edit-dt-name-${dt.id}`}
                              value={editDocTypeName}
                              onChange={(e) => setEditDocTypeName(e.target.value)}
                              required
                            />
                          </div>
                          <div className="space-y-1">
                            <Label htmlFor={`edit-dt-desc-${dt.id}`}>
                              Description
                            </Label>
                            <Input
                              id={`edit-dt-desc-${dt.id}`}
                              value={editDocTypeDescription}
                              onChange={(e) =>
                                setEditDocTypeDescription(e.target.value)
                              }
                            />
                          </div>
                        </div>
                        <div className="space-y-1">
                          <Label htmlFor={`edit-dt-schema-${dt.id}`}>
                            Field Schema JSON
                          </Label>
                          <textarea
                            id={`edit-dt-schema-${dt.id}`}
                            rows={4}
                            className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 font-mono text-xs focus:border-[#004A7C] focus:outline-none"
                            value={editDocTypeFieldsJson}
                            onChange={(e) =>
                              setEditDocTypeFieldsJson(e.target.value)
                            }
                            required
                          />
                        </div>
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <label className="flex items-center gap-2 text-xs text-slate-700">
                            <input
                              type="checkbox"
                              checked={editDocTypeActive}
                              onChange={(e) =>
                                setEditDocTypeActive(e.target.checked)
                              }
                            />
                            Active for extraction &amp; classification
                          </label>
                          <div className="flex items-center gap-2">
                            <Button
                              type="submit"
                              size="sm"
                              disabled={savingDocType}
                            >
                              {savingDocType ? "Saving..." : "Save Schema"}
                            </Button>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              onClick={() => setEditingDocTypeId(null)}
                            >
                              Cancel
                            </Button>
                          </div>
                        </div>
                      </form>
                    )}
                  </div>
                );
              })}
            </div>

            {isAdmin && (
              <form
                onSubmit={handleCreateDocType}
                className="space-y-3 border-t border-slate-200 pt-4"
              >
                <p className="text-sm font-medium text-[#111827]">
                  Add Custom Document Type
                </p>
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="space-y-1">
                    <Label htmlFor="doc-type-slug">Slug</Label>
                    <Input
                      id="doc-type-slug"
                      placeholder="custom_contract"
                      pattern="^[a-z0-9_]+$"
                      value={docTypeSlug}
                      onChange={(e) => setDocTypeSlug(e.target.value)}
                      required
                    />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor="doc-type-name">Display Name</Label>
                    <Input
                      id="doc-type-name"
                      placeholder="Custom Contract"
                      value={docTypeName}
                      onChange={(e) => setDocTypeName(e.target.value)}
                      required
                    />
                  </div>
                </div>
                <div className="space-y-1">
                  <Label htmlFor="doc-type-desc">Description</Label>
                  <Input
                    id="doc-type-desc"
                    placeholder="Agreement scope, effective date, counterparty"
                    value={docTypeDescription}
                    onChange={(e) => setDocTypeDescription(e.target.value)}
                  />
                </div>
                <div className="space-y-1">
                  <Label htmlFor="doc-type-schema">Field Schema JSON</Label>
                  <textarea
                    id="doc-type-schema"
                    rows={3}
                    className="w-full rounded-md border border-slate-300 px-3 py-2 font-mono text-xs focus:border-[#004A7C] focus:outline-none"
                    value={docTypeFieldsJson}
                    onChange={(e) => setDocTypeFieldsJson(e.target.value)}
                    required
                  />
                </div>
                <Button type="submit" size="sm" disabled={creatingDocType}>
                  {creatingDocType ? "Creating..." : "Create Document Type"}
                </Button>
              </form>
            )}
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Active Sessions</CardTitle>
          <CardDescription>
            Inspect signed-in browsers and revoke individual sessions or sign out
            everywhere.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {sessionsQuery.isLoading ? (
            <p className="text-sm text-slate-500">Loading sessions...</p>
          ) : (sessionsQuery.data?.length ?? 0) > 0 ? (
            <div className="divide-y divide-slate-100">
              {sessionsQuery.data!.map((s) => (
                <div
                  key={s.id}
                  className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-sm"
                >
                  <div className="min-w-0 space-y-0.5">
                    <div className="flex items-center gap-2">
                      <span className="truncate font-medium text-[#111827]">
                        {s.ip_address ?? "Unknown IP"}
                      </span>
                      {s.is_current && <Badge variant="success">Current</Badge>}
                    </div>
                    <p className="truncate text-xs text-slate-500">
                      Last active {new Date(s.last_seen_at).toLocaleString()}
                      {s.user_agent ? ` · ${s.user_agent}` : ""}
                    </p>
                  </div>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => handleRevokeSession(s.id, s.is_current)}
                  >
                    Revoke
                  </Button>
                </div>
              ))}
            </div>
          ) : null}

          <div className="pt-2">
            <Button
              variant="destructive"
              onClick={handleLogoutAll}
              disabled={loggingOutAll}
            >
              {loggingOutAll ? "Signing out..." : "Sign out all sessions"}
            </Button>
          </div>
        </CardContent>
      </Card>

      {drainingOrg && (
        <Card className="min-w-0 border-amber-300">
          <CardHeader>
            <CardTitle className="break-words text-amber-900">
              Deactivation In Progress ({drainingOrg.name} · {drainingOrg.slug})
            </CardTitle>
            <CardDescription>
              Workspace API access is frozen while active background jobs and
              AI streams finish draining.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <Alert variant="warning">
              <p className="text-xs">
                Active running jobs: {drainingOrg.active_running_jobs} · Active
                execution leases: {drainingOrg.active_execution_leases}
              </p>
            </Alert>
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                size="sm"
                variant="destructive"
                disabled={deactivating || !deactivatePassword}
                onClick={() => submitDeactivate(drainingOrg.id)}
              >
                {deactivating
                  ? "Finalizing..."
                  : "Retry Finalize Deactivation"}
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => handleCheckDrainStatus(drainingOrg.id)}
              >
                Refresh Drain Status
              </Button>
            </div>
          </CardContent>
        </Card>
      )}

      {activeOrgId && isAdmin && orgQuery.data && (
        <Card className="border-rose-200">
          <CardHeader>
            <CardTitle className="text-rose-800">
              Organization Danger Zone
            </CardTitle>
            <CardDescription>
              Deactivating freezes access immediately, drains active jobs and AI
              streams, revokes pending invitations, and preserves documents,
              workflows, review tasks, and audit history for future restoration.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <Alert variant="warning">
              Confirm both the exact organization name{" "}
              <span className="font-semibold">{orgQuery.data.name}</span> and
              slug{" "}
              <span className="font-mono font-semibold">
                {orgQuery.data.slug}
              </span>{" "}
              to prevent deactivating the wrong workspace.
            </Alert>

            <form
              onSubmit={handleDeactivateOrg}
              className="max-w-lg space-y-3"
            >
              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="deactivate-confirm-name">
                    Confirm Organization Name
                  </Label>
                  <Input
                    id="deactivate-confirm-name"
                    placeholder={orgQuery.data.name}
                    value={deactivateName}
                    onChange={(e) => setDeactivateName(e.target.value)}
                    required
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="deactivate-confirm-slug">
                    Confirm Organization Slug
                  </Label>
                  <Input
                    id="deactivate-confirm-slug"
                    placeholder={orgQuery.data.slug}
                    value={deactivateSlug}
                    onChange={(e) => setDeactivateSlug(e.target.value)}
                    required
                  />
                </div>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="deactivate-password">
                  Administrator Password
                </Label>
                <PasswordInput
                  id="deactivate-password"
                  value={deactivatePassword}
                  onChange={(e) => setDeactivatePassword(e.target.value)}
                  required
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="deactivate-reason">Reason (optional)</Label>
                <Input
                  id="deactivate-reason"
                  placeholder="Workspace archived / handoff complete"
                  value={deactivateReason}
                  onChange={(e) => setDeactivateReason(e.target.value)}
                  maxLength={500}
                />
              </div>
              <Button
                type="submit"
                variant="destructive"
                disabled={deactivating || !deactivateConfirmationValid}
              >
                {deactivating
                  ? "Deactivating Organization..."
                  : "Deactivate Organization"}
              </Button>
            </form>
          </CardContent>
        </Card>
      )}

      {deactivatedOrgs.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>Deactivated &amp; Draining Organizations</CardTitle>
            <CardDescription>
              Restore deactivated organizations you administer without losing
              documents, workflows, or audit history.
            </CardDescription>
          </CardHeader>
          <CardContent className="divide-y divide-slate-100">
            {deactivatedOrgs.map((o) => {
              const isDraining = o.lifecycle_status === "deactivating";
              const hasActiveWork =
                o.active_running_jobs > 0 || o.active_execution_leases > 0;
              const isRestoringThis = restoreTargetId === o.id;
              return (
                <div key={o.id} className="space-y-3 py-3 text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0 flex-1 space-y-0.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="break-words font-medium text-[#111827]">
                          {o.name}
                        </span>
                        <span className="break-all font-mono text-xs text-slate-500">
                          {o.slug}
                        </span>
                        <Badge variant={isDraining ? "warning" : "secondary"}>
                          {isDraining ? "Deactivating (Draining)" : "Deactivated"}
                        </Badge>
                      </div>
                      <p className="text-xs text-slate-500">
                        Generation {o.lifecycle_generation} · Running jobs:{" "}
                        {o.active_running_jobs} · Execution leases:{" "}
                        {o.active_execution_leases}
                        {o.deactivation_reason
                          ? ` · Reason: ${o.deactivation_reason}`
                          : ""}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      {isDraining && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          onClick={() => handleCheckDrainStatus(o.id)}
                        >
                          Refresh Status
                        </Button>
                      )}
                      <Button
                        type="button"
                        size="sm"
                        disabled={hasActiveWork || restoringId === o.id}
                        onClick={() => {
                          setRestoreTargetId(isRestoringThis ? null : o.id);
                          setRestorePassword("");
                        }}
                      >
                        {isRestoringThis ? "Cancel" : "Restore Organization"}
                      </Button>
                    </div>
                  </div>

                  {isRestoringThis && (
                    <form
                      onSubmit={(e) => handleRestoreOrg(e, o.id)}
                      className="flex flex-wrap items-end gap-3 rounded-md border border-slate-200 bg-slate-50 p-3"
                    >
                      <div className="w-full space-y-1 sm:min-w-[220px] sm:flex-1">
                        <Label htmlFor={`restore-password-${o.id}`}>
                          Confirm Password to Restore {o.name} ({o.slug})
                        </Label>
                        <PasswordInput
                          id={`restore-password-${o.id}`}
                          value={restorePassword}
                          onChange={(e) => setRestorePassword(e.target.value)}
                          required
                        />
                      </div>
                      <Button
                        type="submit"
                        size="sm"
                        disabled={restoringId === o.id || !restorePassword}
                      >
                        {restoringId === o.id
                          ? "Restoring..."
                          : "Confirm Restore"}
                      </Button>
                    </form>
                  )}
                </div>
              );
            })}
          </CardContent>
        </Card>
      )}
    </div>
  );
}
