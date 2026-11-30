"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Building2,
  ClipboardList,
  FileText,
  GitBranch,
  LayoutDashboard,
  LogOut,
  Menu,
  MessageSquare,
  Plus,
  Settings,
  ShieldCheck,
  Users,
  X,
} from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { AuthResponse, OrganizationResponse } from "@/types/api";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Alert } from "@/components/ui/alert";
import { cn } from "@/lib/utils";

const activeNav = [
  { href: "/overview", label: "Overview", icon: LayoutDashboard },
  { href: "/team", label: "Team", icon: Users },
  { href: "/audit", label: "Audit Log", icon: ClipboardList },
  { href: "/settings", label: "Settings", icon: Settings },
];

const plannedNav = [
  { label: "Documents", phase: "Phase 2", icon: FileText },
  { label: "Human Review", phase: "Phase 4", icon: ShieldCheck },
  { label: "Knowledge Base", phase: "Phase 5", icon: MessageSquare },
  { label: "Workflows", phase: "Phase 6", icon: GitBranch },
];

export default function DashboardLayout({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const queryClient = useQueryClient();
  const { activeOrgId, setActiveOrgId, mobileNavOpen, setMobileNavOpen } =
    useOrgStore();

  const [creatingOrg, setCreatingOrg] = useState(false);
  const [newOrgName, setNewOrgName] = useState("");
  const [orgError, setOrgError] = useState<string | null>(null);

  const authQuery = useQuery({
    queryKey: ["auth", "me"],
    queryFn: () => apiFetch<AuthResponse>("/api/v1/auth/me"),
  });

  const orgsQuery = useQuery({
    queryKey: ["organizations"],
    queryFn: () => apiFetch<OrganizationResponse[]>("/api/v1/organizations"),
    enabled: authQuery.isSuccess,
  });

  useEffect(() => {
    if (authQuery.isError) {
      const err = authQuery.error;
      if (err instanceof ApiError && err.status === 401) {
        router.replace("/login");
      }
    }
  }, [authQuery.isError, authQuery.error, router]);

  useEffect(() => {
    if (!authQuery.data || !orgsQuery.isSuccess) return;
    const validIds = new Set(orgsQuery.data.map((o) => o.id));

    let nextOrgId: string | null = null;
    if (activeOrgId && validIds.has(activeOrgId)) {
      nextOrgId = activeOrgId;
    } else if (
      authQuery.data.active_organization_id &&
      validIds.has(authQuery.data.active_organization_id)
    ) {
      nextOrgId = authQuery.data.active_organization_id;
    } else if (orgsQuery.data.length > 0) {
      nextOrgId = orgsQuery.data[0].id;
    }

    if (nextOrgId !== activeOrgId) {
      setActiveOrgId(nextOrgId);
    }
  }, [authQuery.data, orgsQuery.isSuccess, orgsQuery.data, activeOrgId, setActiveOrgId]);

  async function handleSwitchOrg(orgId: string) {
    setOrgError(null);
    try {
      await apiFetch<AuthResponse>("/api/v1/auth/switch-org", {
        method: "POST",
        body: JSON.stringify({ organization_id: orgId }),
      });
      setActiveOrgId(orgId);
      await queryClient.invalidateQueries({ queryKey: ["org"] });
    } catch (err) {
      setOrgError(
        err instanceof ApiError ? err.message : "Failed to switch organization.",
      );
    }
  }

  async function handleCreateOrg(e: React.FormEvent) {
    e.preventDefault();
    if (newOrgName.trim().length < 2) {
      setOrgError("Organization name must be at least 2 characters.");
      return;
    }
    setOrgError(null);
    try {
      const created = await apiFetch<OrganizationResponse>(
        "/api/v1/organizations",
        {
          method: "POST",
          body: JSON.stringify({ name: newOrgName.trim() }),
        },
      );
      setNewOrgName("");
      setCreatingOrg(false);
      setActiveOrgId(created.id);
      await queryClient.invalidateQueries({ queryKey: ["organizations"] });
      await queryClient.invalidateQueries({ queryKey: ["org"] });
    } catch (err) {
      setOrgError(
        err instanceof ApiError ? err.message : "Failed to create organization.",
      );
    }
  }

  async function handleLogout() {
    try {
      await apiFetch("/api/v1/auth/logout", { method: "POST" });
    } finally {
      setActiveOrgId(null);
      queryClient.clear();
      router.replace("/login");
    }
  }

  if (authQuery.isLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50">
        <div className="space-y-2 text-center">
          <div className="mx-auto h-6 w-6 animate-spin rounded-full border-2 border-slate-300 border-t-slate-900" />
          <p className="text-sm text-slate-600">Loading workspace...</p>
        </div>
      </div>
    );
  }

  if (authQuery.isError || !authQuery.data) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50 p-4">
        <Alert variant="error">
          Unable to verify session. Redirecting to sign in...
        </Alert>
      </div>
    );
  }

  const orgs = orgsQuery.data ?? [];
  const currentOrg = orgs.find((o) => o.id === activeOrgId) ?? null;

  const sidebarContent = (
    <div className="flex h-full flex-col justify-between bg-white px-3 py-4">
      <div className="space-y-6">
        <div className="flex items-center justify-between px-2">
          <div className="flex items-center gap-2">
            <div className="flex h-8 w-8 items-center justify-center rounded-md bg-slate-900 text-white">
              <ShieldCheck className="h-4 w-4" aria-hidden="true" />
            </div>
            <div>
              <span className="block text-sm font-semibold text-slate-900">
                DocuCentral
              </span>
              <span className="block text-[11px] text-slate-500">
                IDP Platform
              </span>
            </div>
          </div>
          <button
            type="button"
            className="rounded p-1 text-slate-500 hover:bg-slate-100 lg:hidden"
            aria-label="Close navigation"
            onClick={() => setMobileNavOpen(false)}
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <nav aria-label="Workspace navigation" className="space-y-1">
          <p className="px-2 pb-1 text-[11px] font-semibold tracking-wider text-slate-400 uppercase">
            Workspace
          </p>
          {activeNav.map((item) => {
            const Icon = item.icon;
            const active = pathname === item.href;
            return (
              <Link
                key={item.href}
                href={item.href}
                onClick={() => setMobileNavOpen(false)}
                className={cn(
                  "flex items-center gap-2.5 rounded-md px-2.5 py-2 text-sm font-medium transition-colors",
                  active
                    ? "bg-slate-900 text-white"
                    : "text-slate-700 hover:bg-slate-100 hover:text-slate-900",
                )}
              >
                <Icon className="h-4 w-4" aria-hidden="true" />
                {item.label}
              </Link>
            );
          })}
        </nav>

        <div className="space-y-1">
          <p className="px-2 pb-1 text-[11px] font-semibold tracking-wider text-slate-400 uppercase">
            Upcoming Modules
          </p>
          {plannedNav.map((item) => {
            const Icon = item.icon;
            return (
              <div
                key={item.label}
                aria-disabled="true"
                className="flex cursor-not-allowed items-center justify-between rounded-md px-2.5 py-2 text-sm text-slate-400"
              >
                <span className="flex items-center gap-2.5">
                  <Icon className="h-4 w-4" aria-hidden="true" />
                  {item.label}
                </span>
                <Badge variant="outline" className="text-[10px] text-slate-400">
                  {item.phase}
                </Badge>
              </div>
            );
          })}
        </div>
      </div>

      <div className="border-t border-slate-200 pt-3">
        <div className="px-2 pb-2">
          <p className="truncate text-xs font-medium text-slate-900">
            {authQuery.data.user.full_name}
          </p>
          <p className="truncate text-xs text-slate-500">
            {authQuery.data.user.email}
          </p>
        </div>
        <Button
          variant="ghost"
          size="sm"
          className="w-full justify-start text-slate-700"
          onClick={handleLogout}
        >
          <LogOut className="h-4 w-4" aria-hidden="true" />
          Sign out
        </Button>
      </div>
    </div>
  );

  return (
    <div className="flex min-h-screen bg-slate-50">
      {/* Desktop Sidebar */}
      <aside className="hidden w-64 shrink-0 border-r border-slate-200 bg-white lg:block">
        {sidebarContent}
      </aside>

      {/* Mobile Drawer */}
      {mobileNavOpen && (
        <div className="fixed inset-0 z-50 flex lg:hidden">
          <div
            className="fixed inset-0 bg-slate-900/40"
            onClick={() => setMobileNavOpen(false)}
          />
          <aside className="relative z-10 w-64 border-r border-slate-200 bg-white">
            {sidebarContent}
          </aside>
        </div>
      )}

      {/* Main Content */}
      <div className="flex flex-1 flex-col min-w-0">
        <header className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 py-3 sm:px-6">
          <div className="flex items-center gap-3">
            <button
              type="button"
              className="rounded p-1.5 text-slate-600 hover:bg-slate-100 lg:hidden"
              aria-label="Open navigation"
              onClick={() => setMobileNavOpen(true)}
            >
              <Menu className="h-5 w-5" />
            </button>

            <div className="flex items-center gap-2">
              <Building2 className="h-4 w-4 text-slate-500" aria-hidden="true" />
              <label htmlFor="org-switcher" className="sr-only">
                Active Organization
              </label>
              <select
                id="org-switcher"
                value={activeOrgId ?? ""}
                onChange={(e) => {
                  if (e.target.value) handleSwitchOrg(e.target.value);
                }}
                disabled={orgs.length === 0}
                className="h-9 rounded-md border border-slate-300 bg-white px-2.5 text-sm font-medium text-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900"
              >
                {orgs.length === 0 ? (
                  <option value="">No organizations</option>
                ) : (
                  orgs.map((org) => (
                    <option key={org.id} value={org.id}>
                      {org.name} ({org.role})
                    </option>
                  ))
                )}
              </select>
              {currentOrg?.role && (
                <Badge variant="secondary" className="capitalize">
                  {currentOrg.role}
                </Badge>
              )}
            </div>
          </div>

          <Button
            variant="outline"
            size="sm"
            onClick={() => setCreatingOrg((v) => !v)}
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            New Organization
          </Button>
        </header>

        {(creatingOrg || (orgsQuery.isSuccess && orgs.length === 0)) && (
          <div className="border-b border-slate-200 bg-slate-100/70 px-4 py-3 sm:px-6">
            <form
              onSubmit={handleCreateOrg}
              className="flex flex-wrap items-center gap-2"
            >
              <Input
                value={newOrgName}
                onChange={(e) => setNewOrgName(e.target.value)}
                placeholder="Enter organization name (e.g., Acme Finance)"
                aria-label="Organization name"
                className="max-w-xs bg-white"
              />
              <Button type="submit" size="sm">
                Create Organization
              </Button>
              {orgs.length > 0 && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => setCreatingOrg(false)}
                >
                  Cancel
                </Button>
              )}
            </form>
            {orgError && (
              <p className="mt-1.5 text-xs text-red-600">{orgError}</p>
            )}
          </div>
        )}

        <main className="flex-1 p-4 sm:p-6">{children}</main>
      </div>
    </div>
  );
}
