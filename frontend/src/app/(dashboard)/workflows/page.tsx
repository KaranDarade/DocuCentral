"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  OrganizationResponse,
  WebhookDeliveryResponse,
  WorkflowExecutionResponse,
  WorkflowRuleResponse,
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
import { Badge } from "@/components/ui/badge";
import { Alert } from "@/components/ui/alert";

export default function WorkflowsPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const queryClient = useQueryClient();

  const [name, setName] = useState("");
  const [triggerEvent, setTriggerEvent] = useState("validation.failed");
  const [docTypeFilter, setDocTypeFilter] = useState("");
  const [notifyTitle, setNotifyTitle] = useState("");
  const [webhookUrl, setWebhookUrl] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });

  const isAdmin = orgQuery.data?.role === "admin";

  const rulesQuery = useQuery({
    queryKey: ["org", "workflows", activeOrgId],
    queryFn: () => apiFetch<WorkflowRuleResponse[]>("/api/v1/workflows"),
    enabled: Boolean(activeOrgId),
  });

  const execsQuery = useQuery({
    queryKey: ["org", "workflow-executions", activeOrgId],
    queryFn: () =>
      apiFetch<WorkflowExecutionResponse[]>("/api/v1/workflows/executions"),
    enabled: Boolean(activeOrgId),
  });

  const webhooksQuery = useQuery({
    queryKey: ["org", "webhooks", activeOrgId],
    queryFn: () =>
      apiFetch<WebhookDeliveryResponse[]>("/api/v1/workflows/webhooks"),
    enabled: Boolean(activeOrgId),
  });

  async function handleCreateRule(e: React.FormEvent) {
    e.preventDefault();
    setErr(null);
    setMsg(null);
    const actions: Array<Record<string, unknown>> = [
      {
        type: "notify",
        title: notifyTitle.trim() || `Alert: ${name.trim()}`,
      },
    ];
    if (webhookUrl.trim()) {
      actions.push({ type: "webhook", url: webhookUrl.trim() });
    }
    try {
      await apiFetch<WorkflowRuleResponse>("/api/v1/workflows", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          trigger_event: triggerEvent,
          condition_json: docTypeFilter.trim()
            ? { document_type_slug: docTypeFilter.trim() }
            : {},
          actions_json: actions,
        }),
      });
      setName("");
      setNotifyTitle("");
      setWebhookUrl("");
      setMsg("Workflow rule created.");
      await queryClient.invalidateQueries({ queryKey: ["org", "workflows"] });
    } catch (error) {
      setErr(
        error instanceof ApiError ? error.message : "Failed to create rule.",
      );
    }
  }

  async function handleToggle(rule: WorkflowRuleResponse) {
    setErr(null);
    try {
      await apiFetch(`/api/v1/workflows/${rule.id}`, {
        method: "PATCH",
        body: JSON.stringify({ is_active: !rule.is_active }),
      });
      await queryClient.invalidateQueries({ queryKey: ["org", "workflows"] });
    } catch (error) {
      setErr(error instanceof ApiError ? error.message : "Update failed.");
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
        <h1 className="text-xl font-semibold text-[#111827]">
          Workflow Automation
        </h1>
        <p className="text-sm text-slate-600">
          Automate in-app alerts, document tagging, and HMAC-signed SSRF-guarded
          webhooks on extraction and review events.
        </p>
      </div>

      {err && <Alert variant="error">{err}</Alert>}
      {msg && <Alert variant="success">{msg}</Alert>}

      {isAdmin && (
        <Card>
          <CardHeader>
            <CardTitle>Create Workflow Rule</CardTitle>
            <CardDescription>
              Rules run automatically when background pipelines or reviewers
              emit domain events.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form
              onSubmit={handleCreateRule}
              className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3"
            >
              <div className="space-y-1.5">
                <Label htmlFor="wf-name">Rule Name</Label>
                <Input
                  id="wf-name"
                  required
                  placeholder="Notify Finance on Invoice Failure"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="wf-trigger">Trigger Event</Label>
                <select
                  id="wf-trigger"
                  value={triggerEvent}
                  onChange={(e) => setTriggerEvent(e.target.value)}
                  className="h-10 w-full rounded-md border border-slate-300 bg-white px-3 text-sm"
                >
                  <option value="validation.failed">validation.failed</option>
                  <option value="document.extracted">document.extracted</option>
                  <option value="review.completed">review.completed</option>
                  <option value="document.uploaded">document.uploaded</option>
                </select>
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="wf-type">Document Type Filter (optional)</Label>
                <Input
                  id="wf-type"
                  placeholder="invoice"
                  value={docTypeFilter}
                  onChange={(e) => setDocTypeFilter(e.target.value)}
                />
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="wf-notify">Notification Title</Label>
                <Input
                  id="wf-notify"
                  placeholder="Invoice validation alert"
                  value={notifyTitle}
                  onChange={(e) => setNotifyTitle(e.target.value)}
                />
              </div>

              <div className="space-y-1.5 sm:col-span-2">
                <Label htmlFor="wf-webhook">
                  Signed HTTPS Webhook URL (optional)
                </Label>
                <Input
                  id="wf-webhook"
                  type="url"
                  placeholder="https://hooks.example.com/docucentral"
                  value={webhookUrl}
                  onChange={(e) => setWebhookUrl(e.target.value)}
                />
              </div>

              <div className="flex items-end">
                <Button type="submit">Create Rule</Button>
              </div>
            </form>
          </CardContent>
        </Card>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Active &amp; Configured Rules</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            {(rulesQuery.data?.length ?? 0) === 0 ? (
              <p className="text-sm text-slate-500">No workflow rules yet.</p>
            ) : (
              rulesQuery.data!.map((r) => (
                <div
                  key={r.id}
                  className="flex items-center justify-between rounded border border-slate-200 p-3 text-sm"
                >
                  <div>
                    <p className="font-medium text-[#111827]">{r.name}</p>
                    <p className="text-xs text-slate-500">
                      Trigger: <code>{r.trigger_event}</code>
                    </p>
                  </div>
                  <div className="flex items-center gap-2">
                    <Badge variant={r.is_active ? "success" : "secondary"}>
                      {r.is_active ? "Active" : "Paused"}
                    </Badge>
                    {isAdmin && (
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => handleToggle(r)}
                      >
                        {r.is_active ? "Pause" : "Enable"}
                      </Button>
                    )}
                  </div>
                </div>
              ))
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Recent Executions &amp; Webhooks</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            {(execsQuery.data?.length ?? 0) === 0 ? (
              <p className="text-sm text-slate-500">No executions yet.</p>
            ) : (
              execsQuery.data!.slice(0, 10).map((ex) => (
                <div
                  key={ex.id}
                  className="flex items-center justify-between border-b border-slate-100 pb-2 text-xs"
                >
                  <div>
                    <span className="font-medium text-[#111827]">
                      {ex.trigger_event}
                    </span>
                    <p className="text-slate-500">
                      Actions: {ex.actions_taken.join(", ")}
                    </p>
                  </div>
                  <Badge
                    variant={ex.status === "completed" ? "success" : "warning"}
                  >
                    {ex.status}
                  </Badge>
                </div>
              ))
            )}
            {(webhooksQuery.data?.length ?? 0) > 0 && (
              <p className="text-xs text-slate-500 pt-2">
                Webhook deliveries logged: {webhooksQuery.data!.length}
              </p>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
