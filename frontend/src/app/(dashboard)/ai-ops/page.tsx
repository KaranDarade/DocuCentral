"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  AIOpsSummaryResponse,
  AIRunResponse,
  EvalDatasetResponse,
  EvalRunResponse,
} from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Alert } from "@/components/ui/alert";

export default function AIOpsPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const queryClient = useQueryClient();

  const [datasetName, setDatasetName] = useState("");
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const summaryQuery = useQuery({
    queryKey: ["org", "ai-ops", activeOrgId],
    queryFn: () => apiFetch<AIOpsSummaryResponse>("/api/v1/ai-ops/summary"),
    enabled: Boolean(activeOrgId),
  });

  const datasetsQuery = useQuery({
    queryKey: ["org", "eval-datasets", activeOrgId],
    queryFn: () => apiFetch<EvalDatasetResponse[]>("/api/v1/eval/datasets"),
    enabled: Boolean(activeOrgId),
  });

  const runsQuery = useQuery({
    queryKey: ["org", "eval-runs", activeOrgId],
    queryFn: () => apiFetch<EvalRunResponse[]>("/api/v1/eval/runs"),
    enabled: Boolean(activeOrgId),
  });

  const aiRunsQuery = useQuery({
    queryKey: ["org", "ai-runs", activeOrgId],
    queryFn: () => apiFetch<AIRunResponse[]>("/api/v1/ai/runs?limit=20"),
    enabled: Boolean(activeOrgId),
  });

  async function handleCreateDataset(e: React.FormEvent) {
    e.preventDefault();
    if (!datasetName.trim()) return;
    setErr(null);
    setMsg(null);
    try {
      await apiFetch<EvalDatasetResponse>("/api/v1/eval/datasets", {
        method: "POST",
        body: JSON.stringify({ name: datasetName.trim() }),
      });
      setDatasetName("");
      setMsg("Evaluation dataset created.");
      await queryClient.invalidateQueries({ queryKey: ["org", "eval-datasets"] });
    } catch (error) {
      setErr(
        error instanceof ApiError ? error.message : "Failed to create dataset.",
      );
    }
  }

  async function handleSyncAndRun(datasetId: string) {
    setErr(null);
    setMsg(null);
    try {
      const synced = await apiFetch<{ added: number }>(
        `/api/v1/eval/datasets/${datasetId}/sync-from-reviews`,
        { method: "POST" },
      );
      const run = await apiFetch<EvalRunResponse>(
        `/api/v1/eval/datasets/${datasetId}/run`,
        { method: "POST" },
      );
      setMsg(
        `Synced ${synced.added} HITL example(s). Eval completed: F1 ${(run.field_exact_f1 * 100).toFixed(1)}%, Calibrated ECE ${run.calibrated_ece.toFixed(4)}.`,
      );
      await queryClient.invalidateQueries({ queryKey: ["org", "eval-runs"] });
      await queryClient.invalidateQueries({ queryKey: ["org", "ai-ops"] });
    } catch (error) {
      setErr(error instanceof ApiError ? error.message : "Evaluation failed.");
    }
  }

  if (!activeOrgId) {
    return (
      <Alert variant="info">Select or create an organization first.</Alert>
    );
  }

  const s = summaryQuery.data;

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-[#111827]">
          AI Ops, 70/30 Evaluation &amp; Calibration
        </h1>
        <p className="text-sm text-slate-600">
          Monitor model latency, queue health, HITL-grounded field accuracy, and
          holdout ECE/Brier confidence calibration.
        </p>
      </div>

      {msg && <Alert variant="success">{msg}</Alert>}
      {err && <Alert variant="error">{err}</Alert>}

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Card>
          <CardHeader>
            <CardDescription>Total AI Runs</CardDescription>
            <CardTitle>{s?.total_ai_runs ?? 0}</CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Avg latency: {s ? `${s.avg_latency_ms} ms` : "—"}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardDescription>Token Consumption</CardDescription>
            <CardTitle>
              {s ? s.total_prompt_tokens + s.total_completion_tokens : 0}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Prompt + Completion tokens
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardDescription>Latest Holdout F1</CardDescription>
            <CardTitle>
              {s?.latest_eval_run
                ? `${(s.latest_eval_run.field_exact_f1 * 100).toFixed(1)}%`
                : "—"}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Classification acc:{" "}
            {s?.latest_eval_run
              ? `${(s.latest_eval_run.classification_accuracy * 100).toFixed(1)}%`
              : "—"}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardDescription>Calibrated ECE / Brier</CardDescription>
            <CardTitle>
              {s?.latest_eval_run
                ? s.latest_eval_run.calibrated_ece.toFixed(4)
                : "—"}
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-slate-500">
            Brier:{" "}
            {s?.latest_eval_run
              ? s.latest_eval_run.calibrated_brier.toFixed(4)
              : "—"}
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Evaluation Datasets (70/30 Split)</CardTitle>
            <CardDescription>
              Sync approved HITL documents and run temperature calibration +
              holdout evaluation.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <form onSubmit={handleCreateDataset} className="flex gap-2">
              <Input
                placeholder="New dataset (e.g., Q4 Invoices)"
                value={datasetName}
                onChange={(e) => setDatasetName(e.target.value)}
                required
              />
              <Button type="submit" size="sm">
                Create
              </Button>
            </form>

            <div className="divide-y divide-slate-100">
              {(datasetsQuery.data ?? []).map((ds) => (
                <div
                  key={ds.id}
                  className="flex items-center justify-between py-2.5 text-sm"
                >
                  <div>
                    <p className="font-medium text-[#111827]">{ds.name}</p>
                    <p className="text-xs text-slate-500">
                      {new Date(ds.created_at).toLocaleDateString()}
                    </p>
                  </div>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => handleSyncAndRun(ds.id)}
                  >
                    Sync HITL &amp; Run Eval
                  </Button>
                </div>
              ))}
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Calibration &amp; Benchmark Runs</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2.5">
            {(runsQuery.data?.length ?? 0) === 0 ? (
              <p className="text-sm text-slate-500">No evaluation runs yet.</p>
            ) : (
              runsQuery.data!.map((r) => (
                <div
                  key={r.id}
                  className="rounded border border-slate-200 p-3 text-xs space-y-1"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-[#111827]">
                      {r.provider} / {r.model_name}
                    </span>
                    <Badge variant="success">
                      F1 {(r.field_exact_f1 * 100).toFixed(1)}%
                    </Badge>
                  </div>
                  <p className="text-slate-600">
                    Split: {r.calibration_count} cal / {r.holdout_count} holdout
                    · Raw ECE {r.raw_ece.toFixed(4)} → Calibrated ECE{" "}
                    {r.calibrated_ece.toFixed(4)} · Brier{" "}
                    {r.calibrated_brier.toFixed(4)}
                  </p>
                </div>
              ))
            )}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Recent AI Telemetry</CardTitle>
        </CardHeader>
        <CardContent className="divide-y divide-slate-100">
          {(aiRunsQuery.data ?? []).slice(0, 10).map((run) => (
            <div
              key={run.id}
              className="flex flex-wrap items-center justify-between gap-2 py-2 text-xs"
            >
              <div className="flex items-center gap-2">
                <Badge variant="secondary">{run.task_type}</Badge>
                <span className="font-medium text-[#111827]">
                  {run.provider}/{run.model_name}
                </span>
              </div>
              <span className="text-slate-500">
                {run.prompt_tokens + run.completion_tokens} tokens ·{" "}
                {run.latency_ms} ms
              </span>
            </div>
          ))}
        </CardContent>
      </Card>
    </div>
  );
}
