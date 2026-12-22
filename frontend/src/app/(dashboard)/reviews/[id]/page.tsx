"use client";

import { useParams } from "next/navigation";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type { OrganizationResponse, ReviewWorkspaceResponse } from "@/types/api";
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
import { DocumentFilePreview } from "@/components/documents/document-file-preview";

export default function ReviewWorkspacePage() {
  const params = useParams<{ id: string }>();
  const queryClient = useQueryClient();
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const taskId = params.id;

  const [sourceTab, setSourceTab] = useState<"file" | "text">("file");
  const [edits, setEdits] = useState<Record<string, string>>({});
  const [comment, setComment] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });
  const canReview =
    orgQuery.data?.role === "admin" || orgQuery.data?.role === "reviewer";

  const wsQuery = useQuery({
    queryKey: ["org", "review", activeOrgId, taskId],
    queryFn: () =>
      apiFetch<ReviewWorkspaceResponse>(`/api/v1/reviews/${taskId}`),
    enabled: Boolean(activeOrgId && taskId),
  });

  async function handleClaim() {
    setErr(null);
    setMsg(null);
    try {
      await apiFetch(`/api/v1/reviews/${taskId}/claim`, { method: "POST" });
      setMsg("Task claimed.");
      await queryClient.invalidateQueries({ queryKey: ["org", "review"] });
    } catch (error) {
      setErr(error instanceof ApiError ? error.message : "Failed to claim task.");
    }
  }

  async function handleDecision(decision: "approve" | "correct" | "reject") {
    setErr(null);
    setMsg(null);
    setSubmitting(true);
    try {
      await apiFetch(`/api/v1/reviews/${taskId}/decision`, {
        method: "POST",
        body: JSON.stringify({
          decision,
          comment,
          field_updates: edits,
        }),
      });
      setMsg(`Review marked as ${decision}.`);
      setEdits({});
      await queryClient.invalidateQueries({ queryKey: ["org", "review"] });
      await queryClient.invalidateQueries({ queryKey: ["org", "reviews"] });
      await queryClient.invalidateQueries({ queryKey: ["org", "documents"] });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Failed to submit review decision.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  if (!activeOrgId || wsQuery.isLoading) {
    return (
      <p className="text-sm text-slate-500" role="status">
        Loading review workspace...
      </p>
    );
  }
  if (wsQuery.isError || !wsQuery.data) {
    return <Alert variant="error">Review task not found.</Alert>;
  }

  const ws = wsQuery.data;
  const finalized =
    ws.task.status === "approved" ||
    ws.task.status === "rejected" ||
    ws.task.status === "cancelled";
  const fieldsReadOnly = finalized || !canReview;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 max-w-full">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="min-w-0 max-w-full break-words [overflow-wrap:anywhere] text-xl font-semibold text-[#111827]">
              Review: {ws.document.title}
            </h1>
            <Badge
              variant={
                ws.task.status === "approved"
                  ? "success"
                  : ws.task.status === "pending"
                    ? "warning"
                    : "secondary"
              }
            >
              {ws.task.status}
            </Badge>
          </div>
          <p className="text-xs text-slate-500">
            {finalized
              ? `Review finalized (${ws.task.status}). Current extraction values and validation checks are verified below.`
              : ws.task.reason}
          </p>
        </div>

        {canReview && !finalized && ws.task.status === "pending" && (
          <Button variant="outline" size="sm" onClick={handleClaim}>
            Claim Task
          </Button>
        )}
      </div>

      {err && (
        <Alert variant="error">
          <span role="alert">{err}</span>
        </Alert>
      )}
      {msg && (
        <Alert variant="success">
          <span role="status">{msg}</span>
        </Alert>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <Card className="min-w-0 h-fit">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0">
                <CardTitle>Document Evidence</CardTitle>
                <CardDescription>
                  Original file preview and extracted page text side-by-side.
                </CardDescription>
              </div>
              <div className="flex flex-wrap gap-1.5" role="tablist" aria-label="Evidence view">
                <Button
                  type="button"
                  size="sm"
                  variant={sourceTab === "file" ? "default" : "outline"}
                  onClick={() => setSourceTab("file")}
                >
                  Original Preview
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={sourceTab === "text" ? "default" : "outline"}
                  onClick={() => setSourceTab("text")}
                >
                  Extracted Text ({ws.pages.length})
                </Button>
              </div>
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            {sourceTab === "file" ? (
              <DocumentFilePreview
                documentId={ws.document.id}
                title={ws.document.title}
                mimeType={ws.document.mime_type}
                originalFilename={ws.document.original_filename}
                heightClassName="h-[52vh] min-h-[300px] sm:h-[580px]"
              />
            ) : (
              <div className="max-h-[52vh] min-h-[260px] space-y-4 overflow-y-auto sm:max-h-[580px]">
                {ws.pages.map((p) => (
                  <div key={p.id} className="space-y-1">
                    <p className="text-xs font-semibold text-slate-500">
                      Page {p.page_number}
                    </p>
                    <pre className="whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded bg-slate-50 p-3 text-xs text-slate-800">
                      {p.extracted_text}
                    </pre>
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>

        <div className="min-w-0 space-y-6">
          <Card>
            <CardHeader>
              <CardTitle>Validation Checks</CardTitle>
            </CardHeader>
            <CardContent className="space-y-2">
              {ws.validations.map((v) => (
                <div
                  key={v.id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded border border-slate-200 px-3 py-2 text-xs"
                >
                  <span className="min-w-0">
                    <strong className="text-[#111827]">{v.rule_label}:</strong>{" "}
                    {v.message}
                  </span>
                  <Badge variant={v.passed ? "success" : "warning"}>
                    {v.passed ? "Pass" : "Fail"}
                  </Badge>
                </div>
              ))}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Verify &amp; Edit Extracted Fields</CardTitle>
            </CardHeader>
            <CardContent className="space-y-4">
              {ws.fields.map((f) => {
                const value = edits[f.field_key] ?? f.raw_value ?? "";
                return (
                  <div key={f.id} className="space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <Label htmlFor={`field-${f.field_key}`}>
                        {f.field_label}
                      </Label>
                      <span className="text-xs text-slate-500">
                        {f.calibrated_confidence !== null
                          ? `${Math.round(f.calibrated_confidence * 100)}% cal (${Math.round(f.raw_confidence * 100)}% raw)`
                          : `${Math.round(f.raw_confidence * 100)}% raw (uncalibrated)`}
                      </span>
                    </div>
                    <Input
                      id={`field-${f.field_key}`}
                      disabled={fieldsReadOnly}
                      value={value}
                      onChange={(e) =>
                        setEdits((prev) => ({
                          ...prev,
                          [f.field_key]: e.target.value,
                        }))
                      }
                    />
                  </div>
                );
              })}

              <div className="space-y-1">
                <Label htmlFor="review-comment">Reviewer Comment</Label>
                <Input
                  id="review-comment"
                  disabled={fieldsReadOnly}
                  placeholder="Optional audit note..."
                  value={comment}
                  onChange={(e) => setComment(e.target.value)}
                />
              </div>

              {canReview && !finalized && (
                <div className="flex flex-wrap gap-2 pt-2">
                  <Button
                    disabled={submitting}
                    onClick={() =>
                      handleDecision(
                        Object.keys(edits).length > 0 ? "correct" : "approve",
                      )
                    }
                  >
                    {Object.keys(edits).length > 0
                      ? "Save Corrections & Approve"
                      : "Approve Extraction"}
                  </Button>
                  <Button
                    variant="destructive"
                    disabled={submitting}
                    onClick={() => handleDecision("reject")}
                  >
                    Reject
                  </Button>
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  );
}
