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
  const [editingRuleId, setEditingRuleId] = useState<string | null>(null);
  const [editName, setEditName] = useState("");
  const [editTriggerEvent, setEditTriggerEvent] = useState("validation.failed");
  const [editDocTypeFilter, setEditDocTypeFilter] = useState("");
  const [editNotifyTitle, setEditNotifyTitle] = useState("");
  const [editWebhookUrl, setEditWebhookUrl] = useState("");
  const [savingEdit, setSavingEdit] = useState(false);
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

  function startEditRule(rule: WorkflowRuleResponse) {
    setErr(null);
    setMsg(null);
    setEditingRuleId(rule.id);
    setEditName(rule.name);
    setEditTriggerEvent(rule.trigger_event);
    const slugFilter = rule.condition_json?.document_type_slug;
    setEditDocTypeFilter(typeof slugFilter === "string" ? slugFilter : "");
    const notifyAction = rule.actions_json.find((a) => a.type === "notify");
    setEditNotifyTitle(
      typeof notifyAction?.title === "string" ? notifyAction.title : "",
    );
    const webhookAction = rule.actions_json.find((a) => a.type === "webhook");
    setEditWebhookUrl(
      typeof webhookAction?.url === "string" ? webhookAction.url : "",
    );
  }

  async function handleSaveEditRule(
    e: React.FormEvent,
    rule: WorkflowRuleResponse,
  ) {
    e.preventDefault();
    setErr(null);
    setMsg(null);
    setSavingEdit(true);

    const nextCondition: Record<string, unknown> = { ...rule.condition_json };
    if (editDocTypeFilter.trim()) {
      nextCondition.document_type_slug = editDocTypeFilter.trim();
    } else {
      delete nextCondition.document_type_slug;
    }

    const extraActions = rule.actions_json.filter(
      (a) => a.type !== "notify" && a.type !== "webhook",
    );
    const nextActions: Array<Record<string, unknown>> = [
      {
        type: "notify",
        title: editNotifyTitle.trim() || `Alert: ${editName.trim()}`,
      },
      ...extraActions,
    ];
    if (editWebhookUrl.trim()) {
      nextActions.push({ type: "webhook", url: editWebhookUrl.trim() });
    }

    try {
      await apiFetch<WorkflowRuleResponse>(`/api/v1/workflows/${rule.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: editName.trim(),
          trigger_event: editTriggerEvent,
          condition_json: nextCondition,
          actions_json: nextActions,
        }),
      });
      setEditingRuleId(null);
      setMsg("Workflow rule updated.");
      await queryClient.invalidateQueries({ queryKey: ["org", "workflows"] });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Failed to update workflow rule.",
      );
    } finally {
      setSavingEdit(false);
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
      {orgQuery.isSuccess && !isAdmin && (
        <Alert variant="info">
          Read-only view: only organization admins can create, edit, or toggle
          workflow rules.
        </Alert>
      )}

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
        <Card className="min-w-0">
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
                  className="rounded border border-slate-200 p-3 text-sm space-y-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <p className="break-words [overflow-wrap:anywhere] font-medium text-[#111827]">
                        {r.name}
                      </p>
                      <p className="break-words [overflow-wrap:anywhere] text-xs text-slate-500">
                        Trigger: <code>{r.trigger_event}</code>
                        {typeof r.condition_json?.document_type_slug ===
                          "string" &&
                          r.condition_json.document_type_slug && (
                            <> · Type: {r.condition_json.document_type_slug}</>
                          )}
                      </p>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 shrink-0">
                      <Badge variant={r.is_active ? "success" : "secondary"}>
                        {r.is_active ? "Active" : "Paused"}
                      </Badge>
                      {isAdmin && (
                        <>
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() =>
                              editingRuleId === r.id
                                ? setEditingRuleId(null)
                                : startEditRule(r)
                            }
                          >
                            {editingRuleId === r.id ? "Cancel" : "Edit"}
                          </Button>
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => handleToggle(r)}
                          >
                            {r.is_active ? "Pause" : "Enable"}
                          </Button>
                        </>
                      )}
                    </div>
                  </div>
                  {isAdmin && editingRuleId === r.id && (
                    <form
                      onSubmit={(e) => handleSaveEditRule(e, r)}
                      className="grid gap-3 border-t border-slate-100 pt-3 sm:grid-cols-2"
                    >
                      <div className="space-y-1">
                        <Label htmlFor={`edit-wf-name-${r.id}`}>Rule Name</Label>
                        <Input
                          id={`edit-wf-name-${r.id}`}
                          required
                          value={editName}
                          onChange={(e) => setEditName(e.target.value)}
                        />
                      </div>
                      <div className="space-y-1">
                        <Label htmlFor={`edit-wf-trigger-${r.id}`}>
                          Trigger Event
                        </Label>
                        <select
                          id={`edit-wf-trigger-${r.id}`}
                          value={editTriggerEvent}
                          onChange={(e) => setEditTriggerEvent(e.target.value)}
                          className="h-10 w-full rounded-md border border-slate-300 bg-white px-3 text-sm"
                        >
                          <option value="validation.failed">
                            validation.failed
                          </option>
                          <option value="document.extracted">
                            document.extracted
                          </option>
                          <option value="review.completed">
                            review.completed
                          </option>
                          <option value="document.uploaded">
                            document.uploaded
                          </option>
                        </select>
                      </div>
                      <div className="space-y-1">
                        <Label htmlFor={`edit-wf-type-${r.id}`}>
                          Document Type Filter
                        </Label>
                        <Input
                          id={`edit-wf-type-${r.id}`}
                          placeholder="invoice"
                          value={editDocTypeFilter}
                          onChange={(e) => setEditDocTypeFilter(e.target.value)}
                        />
                      </div>
                      <div className="space-y-1">
                        <Label htmlFor={`edit-wf-notify-${r.id}`}>
                          Notification Title
                        </Label>
                        <Input
                          id={`edit-wf-notify-${r.id}`}
                          value={editNotifyTitle}
                          onChange={(e) => setEditNotifyTitle(e.target.value)}
                        />
                      </div>
                      <div className="space-y-1 sm:col-span-2">
                        <Label htmlFor={`edit-wf-webhook-${r.id}`}>
                          Signed HTTPS Webhook URL (optional)
                        </Label>
                        <Input
                          id={`edit-wf-webhook-${r.id}`}
                          type="url"
                          placeholder="https://hooks.example.com/docucentral"
                          value={editWebhookUrl}
                          onChange={(e) => setEditWebhookUrl(e.target.value)}
                        />
                      </div>
                      <div className="flex items-center gap-2 sm:col-span-2">
                        <Button type="submit" size="sm" disabled={savingEdit}>
                          {savingEdit ? "Saving..." : "Save Rule"}
                        </Button>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          onClick={() => setEditingRuleId(null)}
                        >
                          Cancel
                        </Button>
                      </div>
                    </form>
                  )}
                </div>
              ))
            )}
          </CardContent>
        </Card>

        <Card className="min-w-0">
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
                  className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-2 text-xs"
                >
                  <div className="min-w-0 flex-1">
                    <span className="break-words font-medium text-[#111827]">
                      {ex.trigger_event}
                    </span>
                    <p className="break-words [overflow-wrap:anywhere] text-slate-500">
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
