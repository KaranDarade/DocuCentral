"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  Bell,
  Building2,
  ClipboardList,
  FileText,
  GitBranch,
  History,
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
import type {
  AuthResponse,
  NotificationListResponse,
  OrganizationResponse,
} from "@/types/api";
import { Button, buttonVariants } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Alert } from "@/components/ui/alert";
import { DocuCentralBrand } from "@/components/brand/docucentral-logo";
import { cn } from "@/lib/utils";

const workspaceNav = [
  { href: "/overview", label: "Overview", icon: LayoutDashboard, adminOnly: false },
  { href: "/documents", label: "Documents", icon: FileText, adminOnly: false },
  { href: "/reviews", label: "Human Review", icon: ShieldCheck, adminOnly: false },
  { href: "/chat", label: "Knowledge Base", icon: MessageSquare, adminOnly: false },
  { href: "/workflows", label: "Workflows", icon: GitBranch, adminOnly: false },
  { href: "/notifications", label: "Notifications", icon: Bell, adminOnly: false },
  { href: "/ai-ops", label: "AI Ops & Eval", icon: Activity, adminOnly: false },
  { href: "/team", label: "Team", icon: Users, adminOnly: false },
  { href: "/activity", label: "Activity", icon: History, adminOnly: false },
  { href: "/audit", label: "Audit Log", icon: ClipboardList, adminOnly: true },
  { href: "/settings", label: "Settings", icon: Settings, adminOnly: false },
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

  const notifQuery = useQuery({
    queryKey: ["org", "notifications", activeOrgId],
    queryFn: () =>
      apiFetch<NotificationListResponse>("/api/v1/notifications?limit=10"),
    enabled: Boolean(activeOrgId) && orgsQuery.isSuccess,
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
  }, [
    authQuery.data,
    orgsQuery.isSuccess,
    orgsQuery.data,
    activeOrgId,
    setActiveOrgId,
  ]);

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
        err instanceof ApiError
          ? err.message
          : "Failed to switch organization.",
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
        err instanceof ApiError
          ? err.message
          : "Failed to create organization.",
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
      <div className="flex min-h-screen items-center justify-center bg-[#F8FAFC]">
        <div className="space-y-2 text-center">
          <div className="mx-auto h-6 w-6 animate-spin rounded-full border-2 border-slate-300 border-t-[#0F766E]" />
          <p className="text-sm text-slate-600">Loading workspace...</p>
        </div>
      </div>
    );
  }

  if (authQuery.isError || !authQuery.data) {
    const isUnauthenticated =
      authQuery.error instanceof ApiError && authQuery.error.status === 401;
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#F8FAFC] p-4">
        <Alert variant={isUnauthenticated ? "info" : "error"}>
          {isUnauthenticated
            ? "Session ended. Redirecting to sign in..."
            : "Unable to verify session. Redirecting to sign in..."}
        </Alert>
      </div>
    );
  }

  const orgs = orgsQuery.data ?? [];
  const validOrgIds = new Set(orgs.map((o) => o.id));
  const orgInitPending =
    orgsQuery.isLoading ||
    (orgsQuery.isSuccess &&
      orgs.length > 0 &&
      (!activeOrgId || !validOrgIds.has(activeOrgId)));
  const currentOrg = orgs.find((o) => o.id === activeOrgId) ?? null;
  const unreadCount = notifQuery.data?.unread_count ?? 0;

  const sidebarContent = (
    <div className="flex h-full flex-col justify-between bg-white px-3 py-4">
      <div className="space-y-6">
        <div className="flex items-center justify-between px-2">
          <DocuCentralBrand
            size={32}
            subtitle="Document Intelligence"
            titleClassName="text-sm"
            subtitleClassName="text-[11px]"
          />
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
            Platform
          </p>
          {workspaceNav
            .filter((item) => !item.adminOnly || currentOrg?.role === "admin")
            .map((item) => {
              const Icon = item.icon;
              const active =
                pathname === item.href ||
                (item.href !== "/overview" &&
                  pathname.startsWith(`${item.href}/`));
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={() => setMobileNavOpen(false)}
                  className={cn(
                    "flex items-center justify-between rounded-md px-2.5 py-2 text-sm font-medium transition-colors",
                    active
                      ? "bg-[#111827] text-white"
                      : "text-slate-700 hover:bg-slate-100 hover:text-[#111827]",
                  )}
                >
                  <span className="flex items-center gap-2.5">
                    <Icon
                      className={cn("h-4 w-4", active && "text-[#14B8A6]")}
                      aria-hidden="true"
                    />
                    {item.label}
                  </span>
                  {item.href === "/notifications" && unreadCount > 0 && (
                    <Badge variant="success" className="text-[10px]">
                      {unreadCount}
                    </Badge>
                  )}
                </Link>
              );
            })}
        </nav>
      </div>

      <div className="border-t border-slate-200 pt-3">
        <div className="px-2 pb-2">
          <p className="truncate text-xs font-medium text-[#111827]">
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
    <div className="flex min-h-screen bg-[#F8FAFC]">
      <aside className="hidden w-64 shrink-0 border-r border-slate-200 bg-white lg:block">
        {sidebarContent}
      </aside>

      {mobileNavOpen && (
        <div className="fixed inset-0 z-50 flex lg:hidden">
          <div
            className="fixed inset-0 bg-[#111827]/40"
            onClick={() => setMobileNavOpen(false)}
          />
          <aside className="relative z-10 w-64 border-r border-slate-200 bg-white">
            {sidebarContent}
          </aside>
        </div>
      )}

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
              <Building2
                className="h-4 w-4 text-slate-500"
                aria-hidden="true"
              />
              <label htmlFor="org-switcher" className="sr-only">
                Active Organization
              </label>
              <select
                id="org-switcher"
                value={activeOrgId ?? ""}
                onChange={(e) => {
                  if (e.target.value) handleSwitchOrg(e.target.value);
                }}
                disabled={orgsQuery.isLoading || orgs.length === 0}
                className="h-9 max-w-[200px] truncate rounded-md border border-slate-300 bg-white px-2.5 text-sm font-medium text-[#111827] focus:outline-none focus:ring-2 focus:ring-[#0F766E] sm:max-w-xs"
              >
                {orgsQuery.isLoading ? (
                  <option value="">Loading organizations...</option>
                ) : orgs.length === 0 ? (
                  <option value="">No organizations</option>
                ) : (
                  orgs.map((org) => (
                    <option key={org.id} value={org.id}>
                      {org.name} ({org.role} · {org.slug})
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

          <div className="flex items-center gap-2">
            <Link
              href="/notifications"
              aria-label="Notifications inbox"
              className={buttonVariants({
                variant: "ghost",
                size: "sm",
                className: "relative",
              })}
            >
              <Bell className="h-4 w-4" aria-hidden="true" />
              {unreadCount > 0 && (
                <span className="ml-1 rounded-full bg-[#0F766E] px-1.5 py-0.5 text-[10px] text-white">
                  {unreadCount}
                </span>
              )}
            </Link>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setCreatingOrg((v) => !v)}
            >
              <Plus className="h-3.5 w-3.5" aria-hidden="true" />
              New Organization
            </Button>
          </div>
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

        <main className="flex-1 min-w-0 overflow-x-hidden p-4 sm:p-6">
          {orgsQuery.isError ? (
            <Alert variant="error">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span>
                  Unable to load your organizations. Please refresh or retry.
                </span>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => orgsQuery.refetch()}
                >
                  Retry
                </Button>
              </div>
            </Alert>
          ) : orgInitPending ? (
            <div
              className="space-y-4 py-4"
              role="status"
              aria-label="Initializing organization workspace"
            >
              <div className="h-6 w-52 animate-pulse rounded bg-slate-200" />
              <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
                {[0, 1, 2, 3].map((idx) => (
                  <div
                    key={idx}
                    className="h-24 animate-pulse rounded-lg border border-slate-200 bg-white"
                  />
                ))}
              </div>
            </div>
          ) : (
            children
          )}
        </main>
      </div>
    </div>
  );
}
