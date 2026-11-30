"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { OrganizationResponse } from "@/types/api";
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

export default function SettingsPage() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const { activeOrgId, setActiveOrgId } = useOrgStore();
  const [nameOverride, setNameOverride] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [loggingOutAll, setLoggingOutAll] = useState(false);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  const currentName = nameOverride ?? orgQuery.data?.name ?? "";
  const isAdmin = orgQuery.data?.role === "admin";

  async function handleSaveOrg(e: React.FormEvent) {
    e.preventDefault();
    setMsg(null);
    setErr(null);
    try {
      await apiFetch<OrganizationResponse>("/api/v1/organizations/current", {
        method: "PATCH",
        body: JSON.stringify({ name: currentName }),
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
    }
  }

  async function handleLogoutAll() {
    setMsg(null);
    setErr(null);
    setLoggingOutAll(true);
    try {
      await apiFetch("/api/v1/auth/logout-all", { method: "POST" });
      setActiveOrgId(null);
      queryClient.clear();
      router.replace("/login");
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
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
        <h1 className="text-xl font-semibold text-slate-900">Settings</h1>
        <p className="text-sm text-slate-600">
          Organization configuration and session security controls.
        </p>
      </div>

      {msg && <Alert variant="success">{msg}</Alert>}
      {err && <Alert variant="error">{err}</Alert>}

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
                  value={currentName}
                  disabled={!isAdmin}
                  onChange={(e) => setNameOverride(e.target.value)}
                />
              </div>
              {isAdmin && <Button type="submit">Save Changes</Button>}
            </form>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Session Security</CardTitle>
          <CardDescription>
            Revoke all active sessions across every browser and device.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Button
            variant="destructive"
            onClick={handleLogoutAll}
            disabled={loggingOutAll}
          >
            {loggingOutAll ? "Signing out..." : "Sign out all sessions"}
          </Button>
        </CardContent>
      </Card>
    </div>
  );
}
