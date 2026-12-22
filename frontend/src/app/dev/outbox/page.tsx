"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLink, Mail, RefreshCw, Trash2 } from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import type {
  DevOutboxClearResponse,
  DevOutboxListResponse,
  DevOutboxMessage,
} from "@/types/api";
import { DocuCentralBrand } from "@/components/brand/docucentral-logo";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button, buttonVariants } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

function formatKindLabel(kind: string): string {
  if (kind === "password_reset") return "Password Reset";
  if (kind === "organization_invite") return "Workspace Invite";
  return kind.replace(/_/g, " ");
}

const SAFE_ACTION_HOSTS = new Set(["localhost", "127.0.0.1", "::1", "[::1]"]);

function getSafeActionHref(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith("/") && !trimmed.startsWith("//") && !trimmed.startsWith("/\\")) {
    return trimmed;
  }
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    const host = parsed.hostname.toLowerCase();
    const sameOrigin =
      typeof window !== "undefined" && parsed.origin === window.location.origin;
    if (sameOrigin || SAFE_ACTION_HOSTS.has(host)) {
      return parsed.toString();
    }
  } catch {
    return null;
  }
  return null;
}

export default function DevOutboxPage() {
  const queryClient = useQueryClient();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<"html" | "text">("html");
  const [clearing, setClearing] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);

  const listQuery = useQuery({
    queryKey: ["dev", "outbox"],
    queryFn: () => apiFetch<DevOutboxListResponse>("/api/v1/dev/outbox"),
    retry: false,
  });

  const items = useMemo(() => listQuery.data?.items ?? [], [listQuery.data?.items]);
  const activeSelectedId =
    selectedId && items.some((m) => m.id === selectedId)
      ? selectedId
      : (items[0]?.id ?? null);

  useEffect(() => {
    if (selectedId && !items.some((m) => m.id === selectedId)) {
      setSelectedId(items[0]?.id ?? null);
    }
  }, [items, selectedId]);

  const detailQuery = useQuery({
    queryKey: ["dev", "outbox", "detail", activeSelectedId],
    queryFn: () =>
      apiFetch<DevOutboxMessage>(`/api/v1/dev/outbox/${activeSelectedId}`),
    enabled: Boolean(activeSelectedId),
    retry: false,
  });

  async function handleRefresh() {
    setStatusMsg(null);
    setActionErr(null);
    await queryClient.invalidateQueries({ queryKey: ["dev", "outbox"] });
  }

  async function handleClear() {
    if (clearing) return;
    setClearing(true);
    setStatusMsg(null);
    setActionErr(null);
    try {
      const res = await apiFetch<DevOutboxClearResponse>("/api/v1/dev/outbox", {
        method: "DELETE",
      });
      setSelectedId(null);
      setStatusMsg(
        res.cleared === 1
          ? "Cleared 1 captured email."
          : `Cleared ${res.cleared} captured emails.`,
      );
      await queryClient.invalidateQueries({ queryKey: ["dev", "outbox"] });
    } catch (err) {
      setActionErr(
        err instanceof ApiError
          ? err.message
          : "Unable to clear development outbox.",
      );
    } finally {
      setClearing(false);
    }
  }

  const detail = detailQuery.data ?? null;
  const safeHref = detail ? getSafeActionHref(detail.action_url) : null;
  const listErrorMessage =
    listQuery.error instanceof ApiError
      ? listQuery.error.message
      : "Development email outbox is unavailable.";

  return (
    <div className="min-h-screen bg-[#F8FAFC] text-[#111827]">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex flex-wrap items-center gap-3">
            <DocuCentralBrand
              size={30}
              subtitle="Local Dev Outbox Utility"
              titleClassName="text-sm"
              subtitleClassName="text-[11px]"
            />
            <Badge variant="warning">Development Only · Memory-Only</Badge>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Link
              href="/forgot-password"
              className={buttonVariants({ variant: "outline", size: "sm" })}
            >
              Forgot Password
            </Link>
            <Link
              href="/login"
              className={buttonVariants({ variant: "ghost", size: "sm" })}
            >
              Back to Sign In
            </Link>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-6xl space-y-5 px-4 py-6 sm:px-6">
        <Alert variant="warning">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <p className="font-semibold">
                Local Development Utility (Signed-Out Access Permitted)
              </p>
              <p className="text-xs opacity-90">
                Inspect emails captured in memory by ConsoleEmailProvider while
                running locally with EMAIL_PROVIDER=console (max 200 recent
                messages, never persisted to PostgreSQL or enabled in
                staging/production).
              </p>
            </div>
            <Badge variant="secondary">
              {listQuery.data
                ? `${listQuery.data.total} / ${listQuery.data.max_capacity} captured`
                : "0 captured"}
            </Badge>
          </div>
        </Alert>

        <div className="flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-xl font-semibold text-[#111827]">
            Captured Development Emails
          </h1>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={handleRefresh}
              disabled={listQuery.isFetching}
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              {listQuery.isFetching ? "Refreshing..." : "Refresh"}
            </Button>
            <Button
              type="button"
              variant="destructive"
              size="sm"
              onClick={handleClear}
              disabled={clearing || items.length === 0 || listQuery.isError}
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              {clearing ? "Clearing..." : "Clear Outbox"}
            </Button>
          </div>
        </div>

        {statusMsg && <Alert variant="success">{statusMsg}</Alert>}
        {actionErr && <Alert variant="error">{actionErr}</Alert>}

        {listQuery.isLoading ? (
          <Card>
            <CardContent className="py-10 text-center text-sm text-slate-500">
              Loading captured development emails...
            </CardContent>
          </Card>
        ) : listQuery.isError ? (
          <Alert variant="error">
            <p className="font-medium">{listErrorMessage}</p>
            <p className="mt-1 text-xs opacity-90">
              Ensure the backend is running in development/local/test mode with
              EMAIL_PROVIDER=console and accessed from localhost.
            </p>
          </Alert>
        ) : items.length === 0 ? (
          <Card>
            <CardContent className="flex flex-col items-center justify-center gap-2 py-12 text-center">
              <Mail className="h-8 w-8 text-slate-400" aria-hidden="true" />
              <p className="text-sm font-medium text-slate-800">
                No captured emails in memory yet.
              </p>
              <p className="max-w-md text-xs text-slate-500">
                Trigger a password reset on Forgot Password or send a workspace
                invitation, then click Refresh to inspect the email here.
              </p>
            </CardContent>
          </Card>
        ) : (
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-[340px_minmax(0,1fr)]">
            <Card className="h-fit min-w-0">
              <CardHeader className="pb-3">
                <CardTitle className="text-base">Inbox ({items.length})</CardTitle>
                <CardDescription>
                  Newest messages appear first.
                </CardDescription>
              </CardHeader>
              <CardContent className="divide-y divide-slate-100 p-0">
                {items.map((item) => {
                  const isSelected = item.id === activeSelectedId;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      onClick={() => setSelectedId(item.id)}
                      className={`w-full px-4 py-3 text-left transition-colors hover:bg-slate-50 ${
                        isSelected
                          ? "border-l-4 border-[#0F766E] bg-teal-50/50"
                          : ""
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <Badge variant="secondary" className="text-[11px]">
                          {formatKindLabel(item.kind)}
                        </Badge>
                        <span className="text-[11px] text-slate-500">
                          {new Date(item.created_at).toLocaleString()}
                        </span>
                      </div>
                      <p className="mt-1.5 truncate text-sm font-medium text-[#111827]">
                        {item.subject}
                      </p>
                      <p className="truncate text-xs text-slate-600">
                        To: {item.to}
                      </p>
                    </button>
                  );
                })}
              </CardContent>
            </Card>

            <Card className="min-w-0">
              <CardHeader className="space-y-2 border-b border-slate-100">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 flex-1 space-y-1">
                    <CardTitle className="break-words [overflow-wrap:anywhere] text-base">
                      {detail?.subject ?? "Select an email"}
                    </CardTitle>
                    {detail && (
                      <CardDescription className="break-words [overflow-wrap:anywhere]">
                        To <span className="font-medium break-all text-slate-800">{detail.to}</span> ·{" "}
                        {new Date(detail.created_at).toLocaleString()}
                      </CardDescription>
                    )}
                  </div>
                  {detail && (
                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        type="button"
                        size="sm"
                        variant={viewMode === "html" ? "default" : "outline"}
                        onClick={() => setViewMode("html")}
                        disabled={!detail.html_body}
                      >
                        HTML Preview
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant={viewMode === "text" ? "default" : "outline"}
                        onClick={() => setViewMode("text")}
                      >
                        Plain Text
                      </Button>
                    </div>
                  )}
                </div>

                {safeHref && (
                  <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-md border border-teal-200 bg-teal-50/60 px-3 py-2 text-xs">
                    <span className="min-w-0 flex-1 break-all font-mono text-teal-900">
                      {safeHref}
                    </span>
                    <a
                      href={safeHref}
                      className={buttonVariants({ size: "sm", variant: "default" })}
                    >
                      Open Action Link
                      <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                    </a>
                  </div>
                )}
              </CardHeader>

              <CardContent className="pt-4">
                {detailQuery.isLoading ? (
                  <p className="py-8 text-center text-sm text-slate-500">
                    Loading message body...
                  </p>
                ) : detailQuery.isError ? (
                  <Alert variant="error">
                    {detailQuery.error instanceof ApiError
                      ? detailQuery.error.message
                      : "Unable to load selected email."}
                  </Alert>
                ) : !detail ? (
                  <p className="py-8 text-center text-sm text-slate-500">
                    Select an email on the left to inspect its contents.
                  </p>
                ) : viewMode === "html" && detail.html_body ? (
                  <iframe
                    title="Email HTML preview"
                    sandbox=""
                    srcDoc={detail.html_body}
                    className="h-[50vh] min-h-[280px] w-full rounded-md border border-slate-200 bg-white sm:h-[360px]"
                  />
                ) : (
                  <pre className="overflow-x-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-md border border-slate-200 bg-slate-50 p-4 font-mono text-xs text-slate-800">
                    {detail.body || detail.action_url}
                  </pre>
                )}
              </CardContent>
            </Card>
          </div>
        )}
      </main>
    </div>
  );
}
