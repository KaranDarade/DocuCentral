"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, Search, Send } from "lucide-react";
import { apiFetch, apiStreamSSE, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  CitationItem,
  ConversationDetailResponse,
  ConversationResponse,
  DocumentListResponse,
  SearchHitResponse,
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
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";

export default function ChatPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const queryClient = useQueryClient();

  const [selectedConvId, setSelectedConvId] = useState<string | null>(null);
  const [scopeMode, setScopeMode] = useState<"all" | "selected">("all");
  const [selectedDocIds, setSelectedDocIds] = useState<string[]>([]);
  const [question, setQuestion] = useState("");
  const [searchTerm, setSearchTerm] = useState("");
  const [searchResults, setSearchResults] = useState<SearchHitResponse[]>([]);
  const [streamingText, setStreamingText] = useState("");
  const [streamingCitations, setStreamingCitations] = useState<CitationItem[]>(
    [],
  );
  const [sending, setSending] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const docsQuery = useQuery({
    queryKey: ["org", "documents", "chat-scope", activeOrgId],
    queryFn: () => apiFetch<DocumentListResponse>("/api/v1/documents?limit=100"),
    enabled: Boolean(activeOrgId),
  });

  const docs = docsQuery.data?.items ?? [];
  const docTitleMap = new Map(docs.map((d) => [d.id, d.title]));

  const convsQuery = useQuery({
    queryKey: ["org", "conversations", activeOrgId],
    queryFn: () => apiFetch<ConversationResponse[]>("/api/v1/conversations"),
    enabled: Boolean(activeOrgId),
  });

  const activeConvId =
    selectedConvId ?? convsQuery.data?.[0]?.id ?? null;

  const detailQuery = useQuery({
    queryKey: ["org", "conversation", activeOrgId, activeConvId],
    queryFn: () =>
      apiFetch<ConversationDetailResponse>(
        `/api/v1/conversations/${activeConvId}`,
      ),
    enabled: Boolean(activeOrgId && activeConvId),
  });

  function toggleScopeDoc(docId: string) {
    setSelectedDocIds((prev) =>
      prev.includes(docId)
        ? prev.filter((id) => id !== docId)
        : [...prev, docId],
    );
  }

  async function handleNewConversation() {
    setErr(null);
    if (scopeMode === "selected" && selectedDocIds.length === 0) {
      setErr(
        "Select at least one document for scoped chat, or switch scope to All documents.",
      );
      return;
    }
    try {
      const conv = await apiFetch<ConversationResponse>("/api/v1/conversations", {
        method: "POST",
        body: JSON.stringify({
          title:
            scopeMode === "selected"
              ? `Scoped Session (${selectedDocIds.length} doc${selectedDocIds.length === 1 ? "" : "s"})`
              : `Knowledge Session ${new Date().toLocaleTimeString()}`,
          document_ids: scopeMode === "selected" ? selectedDocIds : [],
        }),
      });
      setSelectedConvId(conv.id);
      await queryClient.invalidateQueries({ queryKey: ["org", "conversations"] });
    } catch (error) {
      setErr(
        error instanceof ApiError
          ? error.message
          : "Unable to create conversation.",
      );
    }
  }

  async function handleQuickSearch(e: React.FormEvent) {
    e.preventDefault();
    if (!searchTerm.trim()) return;
    if (scopeMode === "selected" && selectedDocIds.length === 0) {
      setErr(
        "Select at least one document for scoped search, or switch scope to All documents.",
      );
      return;
    }
    setErr(null);
    try {
      const hits = await apiFetch<SearchHitResponse[]>("/api/v1/rag/search", {
        method: "POST",
        body: JSON.stringify({
          query: searchTerm.trim(),
          top_k: 5,
          ...(scopeMode === "selected"
            ? { document_ids: selectedDocIds }
            : {}),
        }),
      });
      setSearchResults(hits);
    } catch (error) {
      setErr(error instanceof ApiError ? error.message : "Search failed.");
    }
  }

  async function handleSendQuestion(e: React.FormEvent) {
    e.preventDefault();
    if (!question.trim()) return;
    if (!activeConvId && scopeMode === "selected" && selectedDocIds.length === 0) {
      setErr(
        "Select at least one document for scoped chat, or switch scope to All documents.",
      );
      return;
    }
    setErr(null);
    setSending(true);
    setStreamingText("");
    setStreamingCitations([]);

    try {
      let convId = activeConvId;
      if (!convId) {
        const created = await apiFetch<ConversationResponse>(
          "/api/v1/conversations",
          {
            method: "POST",
            body: JSON.stringify({
              title: question.trim().slice(0, 60),
              document_ids: scopeMode === "selected" ? selectedDocIds : [],
            }),
          },
        );
        convId = created.id;
        setSelectedConvId(created.id);
      }

      const promptText = question.trim();
      setQuestion("");

      await apiStreamSSE(
        `/api/v1/conversations/${convId}/messages/stream`,
        {
          method: "POST",
          body: JSON.stringify({ content: promptText, top_k: 5 }),
        },
        (eventName, payload) => {
          if (eventName === "chunk" && typeof payload.delta === "string") {
            setStreamingText((prev) => prev + payload.delta);
          } else if (
            eventName === "citations" &&
            Array.isArray(payload.citations)
          ) {
            setStreamingCitations(payload.citations as CitationItem[]);
          }
        },
      );

      setStreamingText("");
      setStreamingCitations([]);
      await queryClient.invalidateQueries({ queryKey: ["org", "conversations"] });
      await queryClient.invalidateQueries({ queryKey: ["org", "conversation"] });
    } catch (error) {
      setErr(
        error instanceof ApiError ? error.message : "Failed to stream answer.",
      );
    } finally {
      setSending(false);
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
          <h1 className="text-xl font-semibold text-[#111827]">
            Knowledge Base &amp; RAG Chat
          </h1>
          <p className="text-sm text-slate-600">
            Hybrid pgvector + full-text retrieval with grounded citations and
            streaming answers.
          </p>
        </div>
        <Button size="sm" onClick={handleNewConversation}>
          <Plus className="h-4 w-4" aria-hidden="true" />
          New Conversation
        </Button>
      </div>

      {err && <Alert variant="error">{err}</Alert>}

      <div className="grid gap-6 lg:grid-cols-3">
        <div className="min-w-0 space-y-4">
          <Card>
            <CardHeader>
              <CardTitle className="text-sm">New Session Document Scope</CardTitle>
              <CardDescription className="text-xs">
                Restrict new chats and quick searches to specific non-archived
                documents, or search across the full workspace.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant={scopeMode === "all" ? "default" : "outline"}
                  onClick={() => setScopeMode("all")}
                >
                  All documents
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant={scopeMode === "selected" ? "default" : "outline"}
                  onClick={() => setScopeMode("selected")}
                >
                  Selected ({selectedDocIds.length})
                </Button>
              </div>
              {scopeMode === "selected" && (
                <div className="max-h-44 space-y-1.5 overflow-y-auto rounded border border-slate-200 p-2">
                  {docs.length === 0 ? (
                    <p className="text-xs text-slate-500">
                      No active documents available in this organization.
                    </p>
                  ) : (
                    docs.map((doc) => (
                      <label
                        key={doc.id}
                        className="flex cursor-pointer items-center justify-between gap-2 rounded px-1.5 py-1 text-xs hover:bg-slate-50"
                      >
                        <span className="flex min-w-0 items-center gap-2">
                          <input
                            type="checkbox"
                            checked={selectedDocIds.includes(doc.id)}
                            onChange={() => toggleScopeDoc(doc.id)}
                          />
                          <span className="truncate font-medium text-[#111827]">
                            {doc.title}
                          </span>
                        </span>
                        <Badge variant="outline" className="shrink-0">
                          {doc.status}
                        </Badge>
                      </label>
                    ))
                  )}
                </div>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="text-sm">Semantic + Keyword Search</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <form onSubmit={handleQuickSearch} className="flex gap-2">
                <Input
                  aria-label="Search knowledge base"
                  placeholder="Search indexed clauses..."
                  value={searchTerm}
                  onChange={(e) => setSearchTerm(e.target.value)}
                />
                <Button type="submit" size="sm" variant="outline">
                  <Search className="h-4 w-4" aria-hidden="true" />
                </Button>
              </form>
              {searchResults.map((hit) => (
                <div
                  key={hit.chunk_id}
                  className="rounded border border-slate-200 p-2.5 text-xs space-y-1"
                >
                  <div className="flex items-center justify-between">
                    <Link
                      href={`/documents/${hit.document_id}`}
                      className="font-semibold text-[#0F766E] hover:underline"
                    >
                      {hit.document_title}
                    </Link>
                    <Badge variant="outline">p.{hit.page_number}</Badge>
                  </div>
                  <p className="text-slate-600 line-clamp-3">{hit.excerpt}</p>
                </div>
              ))}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="text-sm">Conversations</CardTitle>
            </CardHeader>
            <CardContent className="space-y-1">
              {(convsQuery.data?.length ?? 0) === 0 ? (
                <p className="text-xs text-slate-500">
                  Start a conversation on the right.
                </p>
              ) : (
                convsQuery.data!.map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => setSelectedConvId(c.id)}
                    className={`flex w-full items-center justify-between gap-2 rounded px-2.5 py-2 text-left text-xs font-medium ${
                      c.id === activeConvId
                        ? "bg-[#111827] text-white"
                        : "text-slate-700 hover:bg-slate-100"
                    }`}
                  >
                    <span className="min-w-0 truncate">{c.title}</span>
                    {c.document_ids && c.document_ids.length > 0 && (
                      <span
                        className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] ${
                          c.id === activeConvId
                            ? "bg-white/15 text-white"
                            : "bg-slate-200 text-slate-700"
                        }`}
                      >
                        {c.document_ids.length} doc
                        {c.document_ids.length === 1 ? "" : "s"}
                      </span>
                    )}
                  </button>
                ))
              )}
            </CardContent>
          </Card>
        </div>

        <Card className="lg:col-span-2 flex min-w-0 flex-col">
          <CardHeader>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <CardTitle className="min-w-0 truncate">
                {detailQuery.data?.title ?? "Ask Your Documents"}
              </CardTitle>
              {detailQuery.data && (
                <Badge
                  variant="outline"
                  className="max-w-full whitespace-normal text-left [overflow-wrap:anywhere]"
                >
                  {detailQuery.data.document_ids.length > 0
                    ? `Scoped: ${detailQuery.data.document_ids
                        .map((id) => docTitleMap.get(id) ?? id.slice(0, 8))
                        .join(", ")}`
                    : "Scope: All organization documents"}
                </Badge>
              )}
            </div>
            <CardDescription>
              Responses are grounded strictly in tenant-isolated chunks with
              clickable page citations.
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-1 flex-col justify-between gap-4">
            <div className="max-h-[55dvh] min-h-[220px] space-y-4 overflow-y-auto pr-1 sm:max-h-[480px]">
              {(detailQuery.data?.messages ?? []).map((m) => (
                <div
                  key={m.id}
                  className={`rounded-lg p-3.5 text-sm ${
                    m.role === "user"
                      ? "ml-3 bg-[#111827] text-white sm:ml-8"
                      : "mr-2 border border-slate-200 bg-slate-50 text-[#111827] sm:mr-4"
                  }`}
                >
                  <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{m.content}</p>
                  {m.citations && m.citations.length > 0 && (
                    <div className="mt-3 flex flex-wrap gap-1.5 border-t border-slate-200 pt-2">
                      {m.citations.map((cit) => (
                        <Link
                          key={cit.chunk_id}
                          href={`/documents/${cit.document_id}`}
                          className="inline-flex max-w-full items-center gap-1 rounded border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium [overflow-wrap:anywhere] text-[#0F766E] hover:bg-slate-100"
                        >
                          [{cit.index}] {cit.document_title} p.{cit.page_number}
                        </Link>
                      ))}
                    </div>
                  )}
                </div>
              ))}

              {(streamingText || sending) && (
                <div className="mr-2 rounded-lg border border-teal-200 bg-teal-50/40 p-3.5 text-sm text-[#111827] sm:mr-4">
                  <p className="whitespace-pre-wrap break-words [overflow-wrap:anywhere]">
                    {streamingText || "Searching documents..."}
                  </p>
                  {streamingCitations.length > 0 && (
                    <div className="mt-2 flex flex-wrap gap-1.5">
                      {streamingCitations.map((cit) => (
                        <Badge
                          key={cit.chunk_id}
                          variant="success"
                          className="max-w-full whitespace-normal text-left [overflow-wrap:anywhere]"
                        >
                          [{cit.index}] {cit.document_title} p.{cit.page_number}
                        </Badge>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>

            <form onSubmit={handleSendQuestion} className="flex flex-col gap-2 sm:flex-row">
              <Input
                aria-label="Ask a question"
                placeholder="Ask about vendor terms, invoice totals, or clauses..."
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                disabled={sending}
              />
              <Button type="submit" disabled={sending || !question.trim()}>
                <Send className="h-4 w-4" aria-hidden="true" />
                Send
              </Button>
            </form>
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
