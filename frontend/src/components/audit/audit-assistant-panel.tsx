"use client";

import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  ArrowUpRight,
  Bot,
  Database,
  HelpCircle,
  Loader2,
  RefreshCw,
  Send,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  AppliedAuditFiltersResponse,
  AuditAssistantQueryRequest,
  AuditAssistantQueryResponse,
  AuditAssistantSuggestionsResponse,
  AuditHighlightItem,
} from "@/types/api";
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { AuditEventRow } from "@/components/audit/audit-event-row";

interface AssistantTurn {
  id: string;
  question: string;
  response: AuditAssistantQueryResponse;
}

interface AssistantThreadState {
  orgId: string | null;
  turns: AssistantTurn[];
  draftQuestion: string;
  lastFailedQuestion: string | null;
  requestError: string | null;
  requestErrorStatus: number | null;
  highlightedEventByTurn: Record<string, string>;
  expandedEventIds: Record<string, boolean>;
}

const INITIAL_THREAD = (orgId: string | null): AssistantThreadState => ({
  orgId,
  turns: [],
  draftQuestion: "",
  lastFailedQuestion: null,
  requestError: null,
  requestErrorStatus: null,
  highlightedEventByTurn: {},
  expandedEventIds: {},
});

export interface AuditAssistantPanelProps {
  onOpenInAuditLog: (filters: AppliedAuditFiltersResponse) => void;
}

function formatQueryErrorMessage(err: unknown): {
  status: number | null;
  message: string;
} {
  if (err instanceof ApiError) {
    if (err.status === 429) {
      return {
        status: 429,
        message:
          "Rate limit reached (15 requests per 60 seconds). Please wait briefly before sending another question.",
      };
    }
    if (err.status === 401) {
      return {
        status: 401,
        message: "Your session has expired. Please sign in again.",
      };
    }
    if (err.status === 403) {
      return {
        status: 403,
        message:
          "Only organization administrators can query the AI Audit Assistant.",
      };
    }
    if (err.status === 404) {
      return {
        status: 404,
        message:
          "The selected organization is unavailable or inactive.",
      };
    }
    if (err.status === 503) {
      return {
        status: 503,
        message:
          err.message ||
          "AI provider is currently unavailable. Please retry in a moment.",
      };
    }
    return { status: err.status, message: err.message };
  }
  return {
    status: null,
    message: "Unable to query the AI Audit Assistant. Please retry.",
  };
}

function formatAppliedFilterPills(
  applied: AppliedAuditFiltersResponse,
): string[] {
  const pills: string[] = [];
  if (applied.actions.length > 0) {
    pills.push(`Actions: ${applied.actions.join(", ")}`);
  }
  if (applied.actor) {
    pills.push(`Actor: ${applied.actor}`);
  }
  if (applied.resource_type) {
    pills.push(`Resource: ${applied.resource_type}`);
  }
  if (applied.document_query) {
    pills.push(`Document: ${applied.document_query}`);
  }
  if (applied.search_query) {
    pills.push(`Search: ${applied.search_query}`);
  }
  if (applied.date_from || applied.date_to) {
    const start = applied.date_from ? applied.date_from.slice(0, 10) : "start";
    const end = applied.date_to ? applied.date_to.slice(0, 10) : "now";
    pills.push(`Window: ${start} to ${end}`);
  }
  if (applied.include_assistant_usage) {
    pills.push("Includes assistant usage");
  }
  return pills;
}

function explanationBadge(
  source: AuditAssistantQueryResponse["explanation_source"],
): {
  label: string;
  variant: "secondary" | "success" | "warning" | "outline";
} {
  switch (source) {
    case "ai":
      return { label: "AI Explanation", variant: "outline" };
    case "deterministic_local":
      return { label: "Local Deterministic Summary", variant: "success" };
    case "deterministic_fallback":
      return {
        label: "Deterministic Fallback Summary",
        variant: "warning",
      };
    case "system_guardrail":
      return { label: "System Guardrail", variant: "secondary" };
  }
}

export function AuditAssistantPanel({
  onOpenInAuditLog,
}: AuditAssistantPanelProps) {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);

  const [thread, setThread] = useState<AssistantThreadState>(() =>
    INITIAL_THREAD(activeOrgId),
  );
  const [inFlight, setInFlight] = useState<{
    requestId: number;
    orgId: string | null;
  } | null>(null);

  const activeOrgRef = useRef<string | null>(activeOrgId);
  const requestSeqRef = useRef(0);
  const isSubmittingLockRef = useRef<{
    locked: boolean;
    orgId: string | null;
  }>({ locked: false, orgId: activeOrgId });
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    activeOrgRef.current = activeOrgId;
    // Advance request sequence on every org transition so rapid A -> B -> A switches
    // invalidate any in-flight responses belonging to a prior org lifecycle.
    requestSeqRef.current += 1;
    if (isSubmittingLockRef.current.orgId !== activeOrgId) {
      isSubmittingLockRef.current = { locked: false, orgId: activeOrgId };
    }
    const previousAbort = abortRef.current;
    if (previousAbort) {
      previousAbort.abort();
      abortRef.current = null;
    }
  }, [activeOrgId]);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const currentThread =
    thread.orgId === activeOrgId ? thread : INITIAL_THREAD(activeOrgId);
  const isSubmitting = inFlight !== null && inFlight.orgId === activeOrgId;

  const suggestionsQuery = useQuery({
    queryKey: ["org", "audit-assistant-suggestions", activeOrgId],
    queryFn: () =>
      apiFetch<AuditAssistantSuggestionsResponse>(
        "/api/v1/audit/assistant/suggestions",
      ),
    enabled: Boolean(activeOrgId),
  });

  const capabilities = suggestionsQuery.data?.capabilities;
  const maxQuestionLength = capabilities?.max_question_length ?? 500;
  const maxHistoryTurns = capabilities?.max_history_turns ?? 3;
  const providerReady =
    suggestionsQuery.isSuccess && Boolean(suggestionsQuery.data);

  const normalizedDraft = currentThread.draftQuestion.replace(/\s+/g, " ").trim();
  const canSendInput =
    providerReady &&
    !isSubmitting &&
    normalizedDraft.length >= 3 &&
    normalizedDraft.length <= maxQuestionLength;

  function updateCurrentThread(
    updater: (prev: AssistantThreadState) => AssistantThreadState,
  ) {
    setThread((prev) => {
      const base = prev.orgId === activeOrgId ? prev : INITIAL_THREAD(activeOrgId);
      return updater(base);
    });
  }

  async function submitQuestion(rawQuestion: string) {
    const targetOrgId = activeOrgId;
    if (!targetOrgId || !providerReady) return;
    const cleaned = rawQuestion.replace(/\s+/g, " ").trim();
    if (cleaned.length < 3 || cleaned.length > maxQuestionLength) {
      updateCurrentThread((prev) => ({
        ...prev,
        requestErrorStatus: 422,
        requestError: `Questions must be between 3 and ${maxQuestionLength} characters.`,
      }));
      return;
    }

    if (
      isSubmittingLockRef.current.locked &&
      isSubmittingLockRef.current.orgId === targetOrgId
    ) {
      return;
    }

    const requestId = ++requestSeqRef.current;
    isSubmittingLockRef.current = { locked: true, orgId: targetOrgId };

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    const priorQuestions = currentThread.turns
      .slice(-maxHistoryTurns)
      .map((turn) => ({ question: turn.question }));

    const requestBody: AuditAssistantQueryRequest = {
      question: cleaned,
      conversation_history: priorQuestions,
    };

    setInFlight({ requestId, orgId: targetOrgId });
    updateCurrentThread((prev) => ({
      ...prev,
      draftQuestion: "",
      requestError: null,
      requestErrorStatus: null,
      lastFailedQuestion: null,
    }));

    try {
      const data = await apiFetch<AuditAssistantQueryResponse>(
        "/api/v1/audit/assistant/query",
        {
          method: "POST",
          body: JSON.stringify(requestBody),
          orgIdOverride: targetOrgId,
          signal: controller.signal,
        },
      );

      if (
        useOrgStore.getState().activeOrgId !== targetOrgId ||
        activeOrgRef.current !== targetOrgId ||
        requestSeqRef.current !== requestId
      ) {
        return;
      }

      const newTurn: AssistantTurn = {
        id: `turn-${requestId}`,
        question: cleaned,
        response: data,
      };
      updateCurrentThread((prev) => ({
        ...prev,
        turns: [...prev.turns, newTurn],
        requestError: null,
        requestErrorStatus: null,
        lastFailedQuestion: null,
      }));
    } catch (err) {
      if (
        controller.signal.aborted ||
        activeOrgRef.current !== targetOrgId ||
        requestSeqRef.current !== requestId
      ) {
        return;
      }
      const mapped = formatQueryErrorMessage(err);
      updateCurrentThread((prev) => ({
        ...prev,
        requestError: mapped.message,
        requestErrorStatus: mapped.status,
        lastFailedQuestion: cleaned,
      }));
    } finally {
      if (
        isSubmittingLockRef.current.orgId === targetOrgId &&
        requestSeqRef.current === requestId
      ) {
        isSubmittingLockRef.current = { locked: false, orgId: targetOrgId };
      }
      if (abortRef.current === controller) {
        abortRef.current = null;
      }
      setInFlight((prev) =>
        prev?.requestId === requestId ? null : prev,
      );
    }
  }

  function handleFormSubmit(e: React.FormEvent) {
    e.preventDefault();
    void submitQuestion(currentThread.draftQuestion);
  }

  function handleFocusEvidenceEvent(turnId: string, eventId: string) {
    updateCurrentThread((prev) => ({
      ...prev,
      highlightedEventByTurn: {
        ...prev.highlightedEventByTurn,
        [turnId]: eventId,
      },
      expandedEventIds: {
        ...prev.expandedEventIds,
        [`${turnId}:${eventId}`]: true,
      },
    }));

    if (typeof document !== "undefined") {
      const target = document.getElementById(`assistant-event-${turnId}-${eventId}`);
      if (target && typeof target.scrollIntoView === "function") {
        target.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }
  }

  function toggleEventDetails(turnId: string, eventId: string) {
    const key = `${turnId}:${eventId}`;
    updateCurrentThread((prev) => ({
      ...prev,
      expandedEventIds: {
        ...prev.expandedEventIds,
        [key]: !prev.expandedEventIds[key],
      },
    }));
  }

  const suggestionsData = suggestionsQuery.data;

  return (
    <div className="space-y-4 overflow-x-hidden">
      {/* External AI Privacy & Provider Status Banner */}
      {suggestionsQuery.isLoading ? (
        <Alert variant="info" role="status" className="flex items-center gap-2">
          <Loader2 className="h-4 w-4 shrink-0 animate-spin text-[#0F766E]" />
          <span>Checking AI provider status and privacy configuration...</span>
        </Alert>
      ) : suggestionsQuery.isError ? (
        <Alert variant="error" className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0 flex-1">
              <p className="font-semibold">
                Unable to load AI Audit Assistant configuration
              </p>
              <p className="mt-0.5 text-xs">
                {formatQueryErrorMessage(suggestionsQuery.error).message}
              </p>
            </div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void suggestionsQuery.refetch()}
            >
              <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
              Retry
            </Button>
          </div>
        </Alert>
      ) : suggestionsData ? (
        <div
          role="region"
          aria-label="External AI privacy status"
          className={
            suggestionsData.external_ai_enabled
              ? "rounded-lg border border-amber-300 bg-amber-50/90 p-3.5 text-sm text-amber-950"
              : "rounded-lg border border-emerald-200 bg-emerald-50/80 p-3.5 text-sm text-emerald-950"
          }
        >
          <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
            <div className="min-w-0 space-y-1">
              <div className="flex flex-wrap items-center gap-2">
                {suggestionsData.external_ai_enabled ? (
                  <ShieldAlert className="h-4 w-4 shrink-0 text-amber-700" />
                ) : (
                  <ShieldCheck className="h-4 w-4 shrink-0 text-emerald-700" />
                )}
                <span className="font-semibold">
                  {suggestionsData.external_ai_enabled
                    ? "External Cloud AI Enabled"
                    : "External Cloud AI: Disabled – Local/Deterministic Mode"}
                </span>
              </div>
              <p className="text-xs leading-relaxed">
                {suggestionsData.external_ai_enabled
                  ? "Your typed question text may be sent to the configured cloud provider for intent extraction. Raw actor names, emails, document filenames, database UUIDs, and raw metadata remain on the server and are pseudonymized before explanation summaries."
                  : "All audit interpretation and summary generation stay local to this deployment. External cloud AI models never receive your questions or audit history."}
              </p>
            </div>

            <div className="flex shrink-0 flex-wrap gap-1.5 text-xs">
              <Badge variant="outline" className="bg-white/80">
                Provider: {suggestionsData.provider_label}
              </Badge>
              <Badge variant="outline" className="bg-white/80">
                Model: {suggestionsData.model_label}
              </Badge>
              <Badge variant="outline" className="bg-white/80">
                Lookback: {suggestionsData.capabilities.max_lookback_days}d
              </Badge>
            </div>
          </div>
        </div>
      ) : null}

      {/* Main Conversational Workspace */}
      <Card>
        <CardHeader className="space-y-3 pb-4">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0">
              <CardTitle className="flex items-center gap-2 text-base sm:text-lg">
                <Sparkles className="h-4 w-4 shrink-0 text-[#0F766E]" />
                <span>AI Audit Assistant</span>
              </CardTitle>
              <CardDescription>
                Ask read-only natural-language questions across this
                organization&apos;s audit log. Verified PostgreSQL results are
                always separated from AI explanations.
              </CardDescription>
            </div>
            {currentThread.turns.length > 0 && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={isSubmitting}
                onClick={() => setThread(INITIAL_THREAD(activeOrgId))}
              >
                Clear Thread
              </Button>
            )}
          </div>

          {/* Suggested Prompt Chips */}
          {suggestionsData && suggestionsData.suggestions.length > 0 && (
            <div className="space-y-1.5">
              <p className="text-xs font-medium text-slate-500">
                Suggested audit questions
              </p>
              <div className="flex flex-wrap gap-2">
                {suggestionsData.suggestions.map((chip) => (
                  <button
                    key={chip.label}
                    type="button"
                    disabled={!providerReady || isSubmitting}
                    onClick={() => void submitQuestion(chip.question)}
                    className="max-w-full rounded-full border border-slate-200 bg-slate-50 px-3 py-1 text-left text-xs font-medium text-slate-700 transition-colors hover:border-[#0F766E]/40 hover:bg-teal-50/60 hover:text-[#0F766E] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0F766E] disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    <span className="break-words">{chip.label}</span>
                  </button>
                ))}
              </div>
            </div>
          )}
        </CardHeader>

        <CardContent className="space-y-5">
          {/* Empty State */}
          {currentThread.turns.length === 0 && !isSubmitting && !currentThread.requestError && (
            <div className="rounded-lg border border-dashed border-slate-200 bg-slate-50/70 p-6 text-center">
              <Bot className="mx-auto h-8 w-8 text-slate-400" />
              <p className="mt-2 text-sm font-medium text-[#111827]">
                Ask a question about your organization&apos;s audit history
              </p>
              <p className="mt-1 text-xs text-slate-500">
                Conversation context stays in memory only (up to{" "}
                {maxHistoryTurns} prior user questions) and clears automatically
                if you switch organizations.
              </p>
            </div>
          )}

          {/* Conversation Thread */}
          {currentThread.turns.map((turn) => {
            const res = turn.response;
            const filterPills = formatAppliedFilterPills(res.applied_filters);
            const badgeInfo = explanationBadge(res.explanation_source);
            const knownEventIds = new Set(res.events.map((ev) => ev.id));
            const activeHighlightedId =
              currentThread.highlightedEventByTurn[turn.id];

            return (
              <div
                key={turn.id}
                className="space-y-3 rounded-lg border border-slate-200 bg-white p-3.5 sm:p-4"
              >
                {/* Admin Question Bubble */}
                <div className="flex items-start justify-between gap-2 border-b border-slate-100 pb-2.5">
                  <div className="min-w-0">
                    <span className="text-[11px] font-semibold tracking-wide text-slate-400 uppercase">
                      Admin Question
                    </span>
                    <p className="mt-0.5 text-sm font-medium break-words text-[#111827]">
                      {turn.question}
                    </p>
                  </div>
                  <Badge variant="outline" className="shrink-0 capitalize">
                    {res.status.replace(/_/g, " ")}
                  </Badge>
                </div>

                {/* Clarification / Out-of-scope Guardrail */}
                {(res.status === "needs_clarification" ||
                  res.status === "out_of_scope") && (
                  <Alert
                    variant={
                      res.status === "out_of_scope" ? "warning" : "info"
                    }
                  >
                    <div className="flex items-start gap-2">
                      <HelpCircle className="mt-0.5 h-4 w-4 shrink-0" />
                      <div className="min-w-0 space-y-1">
                        <p className="font-medium break-words">
                          {res.summary}
                        </p>
                        {res.limitations && (
                          <p className="text-xs break-words opacity-90">
                            {res.limitations}
                          </p>
                        )}
                      </div>
                    </div>
                  </Alert>
                )}

                {/* AI Explanation Section vs Verified DB Results Section */}
                {(res.status === "answered" || res.status === "no_results") && (
                  <div className="space-y-4">
                    {/* B. AI Explanation (Separated Clearly from Verified DB Data) */}
                    <section
                      aria-label="AI Explanation"
                      className="space-y-2.5 rounded-md border border-slate-200 bg-slate-50/70 p-3.5"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 text-xs font-semibold text-slate-700">
                          <Bot className="h-4 w-4 text-[#0F766E]" />
                          <span>AI Explanation</span>
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Badge variant={badgeInfo.variant}>
                            {badgeInfo.label}
                          </Badge>
                          <Badge variant="outline" className="bg-white">
                            {res.provider_metadata.provider} /{" "}
                            {res.provider_metadata.model}
                          </Badge>
                        </div>
                      </div>

                      {res.provider_metadata.degraded && (
                        <Alert variant="warning" className="py-2 text-xs">
                          <div className="flex items-start gap-2">
                            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                            <span>
                              Degraded mode: AI narrative generation failed or
                              returned unverified claims, so this summary was
                              built deterministically from verified PostgreSQL
                              results.
                            </span>
                          </div>
                        </Alert>
                      )}

                      <p className="text-sm leading-relaxed break-words text-[#111827]">
                        {res.summary}
                      </p>

                      {/* Verified Highlights & Evidence References */}
                      {res.highlights.length > 0 && (
                        <ul className="space-y-2 pt-1">
                          {res.highlights.map(
                            (item: AuditHighlightItem, idx: number) => {
                              // Pair event_ids with event_aliases before filtering so aliases remain aligned.
                              const verifiedEventRefs = item.event_ids
                                .map((evId, refIdx) => ({
                                  id: evId,
                                  alias:
                                    item.event_aliases[refIdx] ??
                                    `Event ${evId.slice(0, 8)}`,
                                }))
                                .filter((pair) => knownEventIds.has(pair.id));

                              const knownActionKeys = new Set(
                                res.aggregates.action_counts.map(
                                  (ac) => ac.action,
                                ),
                              );
                              const knownActorKeys = new Set([
                                ...res.aggregates.top_actors.map(
                                  (a) => a.actor_name,
                                ),
                                ...res.events.map((ev) => ev.actor_name),
                              ]);
                              const validAggregateKey = (() => {
                                if (!item.aggregate_key) return null;
                                if (item.evidence_type === "action_aggregate") {
                                  return knownActionKeys.has(item.aggregate_key)
                                    ? item.aggregate_key
                                    : null;
                                }
                                if (item.evidence_type === "actor_aggregate") {
                                  return knownActorKeys.has(item.aggregate_key)
                                    ? item.aggregate_key
                                    : null;
                                }
                                if (
                                  item.evidence_type === "period_comparison" &&
                                  res.aggregates.comparison_counts
                                ) {
                                  return item.aggregate_key ===
                                    "comparison_counts"
                                    ? "comparison_counts"
                                    : null;
                                }
                                return null;
                              })();

                              return (
                                <li
                                  key={`${turn.id}-hi-${idx}`}
                                  className="rounded border border-slate-200 bg-white p-2.5 text-xs text-slate-700"
                                >
                                  <p className="break-words text-slate-800">
                                    {item.text}
                                  </p>
                                  {(verifiedEventRefs.length > 0 ||
                                    validAggregateKey) && (
                                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                                      <span className="text-[11px] font-medium text-slate-500">
                                        Verified evidence:
                                      </span>
                                      {verifiedEventRefs.map((ref) => (
                                        <button
                                          key={ref.id}
                                          type="button"
                                          onClick={() =>
                                            handleFocusEvidenceEvent(
                                              turn.id,
                                              ref.id,
                                            )
                                          }
                                          className="inline-flex items-center rounded border border-[#0F766E]/30 bg-teal-50 px-2 py-0.5 font-mono text-[11px] font-medium text-[#0F766E] hover:bg-teal-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0F766E]"
                                        >
                                          {ref.alias} ({ref.id.slice(0, 8)})
                                        </button>
                                      ))}
                                      {validAggregateKey && (
                                        <Badge variant="secondary">
                                          Aggregate: {validAggregateKey}
                                        </Badge>
                                      )}
                                    </div>
                                  )}
                                </li>
                              );
                            },
                          )}
                        </ul>
                      )}

                      {res.limitations && (
                        <p className="text-xs break-words text-slate-600">
                          <span className="font-medium">Note:</span>{" "}
                          {res.limitations}
                        </p>
                      )}
                    </section>

                    {/* A. Verified Database Results */}
                    <section
                      aria-label="Verified Database Results"
                      className="space-y-3 rounded-md border border-slate-200 bg-white p-3.5"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-2.5">
                        <div className="flex items-center gap-1.5 text-xs font-semibold text-[#111827]">
                          <Database className="h-4 w-4 text-[#0F766E]" />
                          <span>Verified Database Results</span>
                        </div>
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          onClick={() => onOpenInAuditLog(res.applied_filters)}
                        >
                          <span>Open in Audit Log</span>
                          <ArrowUpRight className="ml-1 h-3.5 w-3.5" />
                        </Button>
                      </div>

                      {/* Counts & Truncation */}
                      <div className="grid gap-2 sm:grid-cols-3">
                        <div className="rounded border border-slate-100 bg-slate-50 px-3 py-2">
                          <p className="text-[11px] font-medium text-slate-500">
                            Total Matching Records
                          </p>
                          <p className="text-base font-semibold text-[#111827]">
                            {res.aggregates.total_matching}
                          </p>
                        </div>
                        <div className="rounded border border-slate-100 bg-slate-50 px-3 py-2">
                          <p className="text-[11px] font-medium text-slate-500">
                            Returned Records
                          </p>
                          <p className="text-base font-semibold text-[#111827]">
                            {res.aggregates.returned_count}
                          </p>
                        </div>
                        <div className="rounded border border-slate-100 bg-slate-50 px-3 py-2">
                          <p className="text-[11px] font-medium text-slate-500">
                            Result Completeness
                          </p>
                          <p className="text-sm font-medium text-[#111827]">
                            {res.aggregates.truncated
                              ? "Truncated (use Audit Log for all)"
                              : "Complete result set"}
                          </p>
                        </div>
                      </div>

                      {/* Period Comparison */}
                      {res.aggregates.comparison_counts && (
                        <div className="rounded border border-slate-200 bg-slate-50/60 px-3 py-2 text-xs text-slate-700">
                          <span className="font-semibold">
                            Period Comparison:
                          </span>{" "}
                          Primary period{" "}
                          <strong>
                            {res.aggregates.comparison_counts.primary_total}
                          </strong>{" "}
                          vs. comparison period{" "}
                          <strong>
                            {res.aggregates.comparison_counts.comparison_total}
                          </strong>{" "}
                          (Delta:{" "}
                          <strong>
                            {res.aggregates.comparison_counts.delta >= 0
                              ? `+${res.aggregates.comparison_counts.delta}`
                              : res.aggregates.comparison_counts.delta}
                          </strong>
                          )
                        </div>
                      )}

                      {/* Ambiguous Actors Notice */}
                      {res.ambiguous_actors.length > 1 && (
                        <Alert variant="warning" className="py-2 text-xs">
                          Multiple matching actors found:{" "}
                          {res.ambiguous_actors.join(", ")}.
                        </Alert>
                      )}

                      {/* Applied Filters */}
                      {filterPills.length > 0 && (
                        <div className="space-y-1">
                          <p className="text-[11px] font-medium text-slate-500">
                            Applied Filters
                          </p>
                          <div className="flex flex-wrap gap-1.5">
                            {filterPills.map((pill) => (
                              <Badge key={pill} variant="secondary">
                                {pill}
                              </Badge>
                            ))}
                          </div>
                        </div>
                      )}

                      {/* Action Counts & Top Actors */}
                      {(res.aggregates.action_counts.length > 0 ||
                        res.aggregates.top_actors.length > 0) && (
                        <div className="grid gap-3 md:grid-cols-2">
                          {res.aggregates.action_counts.length > 0 && (
                            <div className="space-y-1.5 rounded border border-slate-100 p-2.5">
                              <p className="text-xs font-semibold text-slate-600">
                                Action Counts
                              </p>
                              <ul className="space-y-1 text-xs">
                                {res.aggregates.action_counts.map((ac) => (
                                  <li
                                    key={ac.action}
                                    className="flex items-center justify-between gap-2"
                                  >
                                    <span className="font-mono break-all text-slate-700">
                                      {ac.action}
                                    </span>
                                    <Badge variant="secondary">
                                      {ac.count}
                                    </Badge>
                                  </li>
                                ))}
                              </ul>
                            </div>
                          )}

                          {res.aggregates.top_actors.length > 0 && (
                            <div className="space-y-1.5 rounded border border-slate-100 p-2.5">
                              <p className="text-xs font-semibold text-slate-600">
                                Top Actors
                              </p>
                              <ul className="space-y-1 text-xs">
                                {res.aggregates.top_actors.map((act, aIdx) => (
                                  <li
                                    key={`${act.actor_user_id ?? "sys"}-${aIdx}`}
                                    className="flex items-center justify-between gap-2"
                                  >
                                    <span className="min-w-0 truncate text-slate-700">
                                      {act.actor_name}
                                      {act.actor_email
                                        ? ` (${act.actor_email})`
                                        : ""}
                                    </span>
                                    <Badge variant="secondary">
                                      {act.count}
                                    </Badge>
                                  </li>
                                ))}
                              </ul>
                            </div>
                          )}
                        </div>
                      )}

                      {/* Supporting Records or No-Results Message */}
                      {res.status === "no_results" || res.events.length === 0 ? (
                        <p className="py-2 text-xs text-slate-500">
                          No audit records matched these filters in the
                          selected organization.
                        </p>
                      ) : (
                        <div className="space-y-1">
                          <p className="text-xs font-semibold text-slate-600">
                            Supporting Audit Records
                          </p>
                          <div className="divide-y divide-slate-100">
                            {res.events.map((ev) => {
                              const expKey = `${turn.id}:${ev.id}`;
                              return (
                                <AuditEventRow
                                  key={ev.id}
                                  elementId={`assistant-event-${turn.id}-${ev.id}`}
                                  event={ev}
                                  highlighted={activeHighlightedId === ev.id}
                                  isExpanded={Boolean(
                                    currentThread.expandedEventIds[expKey],
                                  )}
                                  onToggleExpanded={(id) =>
                                    toggleEventDetails(turn.id, id)
                                  }
                                />
                              );
                            })}
                          </div>
                        </div>
                      )}
                    </section>
                  </div>
                )}
              </div>
            );
          })}

          {/* Active Loading Indicator */}
          {isSubmitting && (
            <div
              role="status"
              aria-live="polite"
              className="flex items-center gap-2 rounded-md border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-sm text-slate-700"
            >
              <Loader2 className="h-4 w-4 shrink-0 animate-spin text-[#0F766E]" />
              <span>
                Querying verified audit logs and generating explanation...
              </span>
            </div>
          )}

          {/* Error & Retry State */}
          {currentThread.requestError && (
            <Alert variant="error">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="min-w-0 flex-1 break-words">
                  {currentThread.requestError}
                </p>
                {currentThread.lastFailedQuestion && providerReady && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={isSubmitting}
                    onClick={() =>
                      void submitQuestion(currentThread.lastFailedQuestion ?? "")
                    }
                  >
                    <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                    Retry
                  </Button>
                )}
              </div>
            </Alert>
          )}

          {/* Question Form */}
          <form onSubmit={handleFormSubmit} className="space-y-2">
            <label
              htmlFor="audit-assistant-question"
              className="block text-xs font-medium text-slate-600"
            >
              Ask an audit question
            </label>
            <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
              <div className="min-w-0 flex-1">
                <textarea
                  id="audit-assistant-question"
                  aria-label="Ask an audit question"
                  rows={2}
                  maxLength={maxQuestionLength}
                  disabled={!providerReady || isSubmitting}
                  placeholder={
                    providerReady
                      ? "e.g. Show documents archived in the last 30 days"
                      : "Waiting for provider status..."
                  }
                  value={currentThread.draftQuestion}
                  onChange={(e) => {
                    const val = e.target.value;
                    updateCurrentThread((prev) => ({
                      ...prev,
                      draftQuestion: val,
                    }));
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      if (canSendInput) {
                        void submitQuestion(currentThread.draftQuestion);
                      }
                    }
                  }}
                  className="w-full resize-y rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-[#111827] placeholder:text-slate-400 focus:border-[#0F766E] focus:ring-2 focus:ring-[#0F766E]/20 focus:outline-none disabled:cursor-not-allowed disabled:bg-slate-100"
                />
              </div>
              <Button
                type="submit"
                disabled={!canSendInput}
                className="w-full shrink-0 sm:w-auto"
              >
                <Send className="mr-1.5 h-4 w-4" />
                {isSubmitting ? "Sending..." : "Send"}
              </Button>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-500">
              <span>
                Read-only query scope • Max {maxHistoryTurns} prior questions in
                session memory
              </span>
              <span>
                {currentThread.draftQuestion.length}/{maxQuestionLength}
              </span>
            </div>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
