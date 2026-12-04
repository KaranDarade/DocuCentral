"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  NotificationListResponse,
  NotificationPreferenceSchema,
} from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Alert } from "@/components/ui/alert";

export default function NotificationsPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const queryClient = useQueryClient();
  const [unreadOnly, setUnreadOnly] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const listQuery = useQuery({
    queryKey: ["org", "notifications", activeOrgId, unreadOnly],
    queryFn: () =>
      apiFetch<NotificationListResponse>(
        `/api/v1/notifications?unread_only=${unreadOnly}`,
      ),
    enabled: Boolean(activeOrgId),
  });

  const prefQuery = useQuery({
    queryKey: ["org", "notification-prefs", activeOrgId],
    queryFn: () =>
      apiFetch<NotificationPreferenceSchema>("/api/v1/notifications/preferences"),
    enabled: Boolean(activeOrgId),
  });

  async function markRead(id: string) {
    await apiFetch(`/api/v1/notifications/${id}/read`, { method: "POST" });
    await queryClient.invalidateQueries({ queryKey: ["org", "notifications"] });
  }

  async function markAllRead() {
    await apiFetch("/api/v1/notifications/read-all", { method: "POST" });
    setMsg("All notifications marked as read.");
    await queryClient.invalidateQueries({ queryKey: ["org", "notifications"] });
  }

  async function togglePref(key: keyof NotificationPreferenceSchema) {
    if (!prefQuery.data) return;
    setErr(null);
    const updated = { ...prefQuery.data, [key]: !prefQuery.data[key] };
    try {
      await apiFetch<NotificationPreferenceSchema>(
        "/api/v1/notifications/preferences",
        {
          method: "PUT",
          body: JSON.stringify(updated),
        },
      );
      await queryClient.invalidateQueries({
        queryKey: ["org", "notification-prefs"],
      });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to save preferences.",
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
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-[#111827]">Notifications</h1>
          <p className="text-sm text-slate-600">
            Workflow alerts, validation warnings, and review handoffs.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => setUnreadOnly((v) => !v)}
          >
            {unreadOnly ? "Showing Unread" : "Unread Only"}
          </Button>
          <Button size="sm" onClick={markAllRead}>
            Mark All Read
          </Button>
        </div>
      </div>

      {msg && <Alert variant="success">{msg}</Alert>}
      {err && <Alert variant="error">{err}</Alert>}

      <div className="grid gap-6 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>
              Inbox ({listQuery.data?.unread_count ?? 0} unread)
            </CardTitle>
          </CardHeader>
          <CardContent className="divide-y divide-slate-100">
            {(listQuery.data?.items.length ?? 0) === 0 ? (
              <p className="text-sm text-slate-500">Inbox is empty.</p>
            ) : (
              listQuery.data!.items.map((n) => (
                <div
                  key={n.id}
                  className="flex flex-wrap items-start justify-between gap-3 py-3"
                >
                  <div className="space-y-1">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium text-[#111827]">
                        {n.title}
                      </span>
                      {!n.is_read && <Badge variant="success">New</Badge>}
                    </div>
                    <p className="text-xs text-slate-600">{n.body}</p>
                    {n.link_path && (
                      <Link
                        href={n.link_path}
                        className="inline-block text-xs font-medium text-[#0F766E] hover:underline"
                      >
                        Inspect Document
                      </Link>
                    )}
                  </div>
                  {!n.is_read && (
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => markRead(n.id)}
                    >
                      Mark Read
                    </Button>
                  )}
                </div>
              ))
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Preferences</CardTitle>
            <CardDescription>Control channel delivery.</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-sm">
            {prefQuery.data &&
              (
                [
                  ["in_app_enabled", "In-app inbox alerts"],
                  ["email_enabled", "Email summaries"],
                  ["notify_on_review", "Review required alerts"],
                  ["notify_on_workflow", "Workflow automation alerts"],
                ] as const
              ).map(([k, label]) => (
                <label
                  key={k}
                  className="flex items-center justify-between gap-2 cursor-pointer"
                >
                  <span>{label}</span>
                  <input
                    type="checkbox"
                    checked={prefQuery.data[k]}
                    onChange={() => togglePref(k)}
                    className="h-4 w-4 accent-[#0F766E]"
                  />
                </label>
              ))}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
