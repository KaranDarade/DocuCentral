"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, RefreshCw, Trash2 } from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  DocumentDetailResponse,
  DocumentExtractionResponse,
  DocumentPageResponse,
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

export default function DocumentDetailPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const queryClient = useQueryClient();
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const docId = params.id;

  const [tab, setTab] = useState<"pages" | "extraction" | "preview">("extraction");
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const detailQuery = useQuery({
    queryKey: ["org", "document", activeOrgId, docId],
    queryFn: () => apiFetch<DocumentDetailResponse>(`/api/v1/documents/${docId}`),
    enabled: Boolean(activeOrgId && docId),
  });

  const pagesQuery = useQuery({
    queryKey: ["org", "document", activeOrgId, docId, "pages"],
    queryFn: () =>
      apiFetch<DocumentPageResponse[]>(`/api/v1/documents/${docId}/pages`),
    enabled: Boolean(activeOrgId && docId),
  });

  const extractionQuery = useQuery({
    queryKey: ["org", "document", activeOrgId, docId, "extraction"],
    queryFn: () =>
      apiFetch<DocumentExtractionResponse>(
        `/api/v1/documents/${docId}/extraction`,
      ),
    enabled: Boolean(activeOrgId && docId),
  });

  async function handleReprocess() {
    setMsg(null);
    setErr(null);
    try {
      await apiFetch(`/api/v1/documents/${docId}/reprocess`, {
        method: "POST",
        body: JSON.stringify({ job_type: "parse_document" }),
      });
      setMsg("Reprocessing job queued.");
      await queryClient.invalidateQueries({ queryKey: ["org", "document"] });
    } catch (error) {
      setErr(
        error instanceof ApiError ? error.message : "Failed to reprocess.",
      );
    }
  }

  async function handleDelete() {
    setErr(null);
    try {
      await apiFetch(`/api/v1/documents/${docId}`, { method: "DELETE" });
      await queryClient.invalidateQueries({ queryKey: ["org", "documents"] });
      router.replace("/documents");
    } catch (error) {
      setErr(
        error instanceof ApiError ? error.message : "Failed to archive document.",
      );
    }
  }

  if (detailQuery.isLoading) {
    return <p className="text-sm text-slate-500">Loading document...</p>;
  }

  if (detailQuery.isError || !detailQuery.data) {
    return <Alert variant="error">Document not found or inaccessible.</Alert>;
  }

  const doc = detailQuery.data;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <h1 className="text-xl font-semibold text-[#111827]">{doc.title}</h1>
            <Badge
              variant={
                doc.status === "approved" || doc.status === "validated"
                  ? "success"
                  : doc.status === "needs_review"
                    ? "warning"
                    : "secondary"
              }
            >
              {doc.status}
            </Badge>
          </div>
          <p className="text-xs text-slate-500">
            {doc.original_filename} · {doc.mime_type} · {(doc.size_bytes / 1024).toFixed(1)} KB
            {doc.document_type_slug ? ` · Type: ${doc.document_type_slug}` : ""}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <a href={`/api/v1/documents/${doc.id}/download`} download>
            <Button variant="outline" size="sm">
              <Download className="h-3.5 w-3.5" aria-hidden="true" />
              Download
            </Button>
          </a>
          <Button variant="outline" size="sm" onClick={handleReprocess}>
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Reprocess
          </Button>
          <Button variant="destructive" size="sm" onClick={handleDelete}>
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
            Archive
          </Button>
        </div>
      </div>

      {msg && <Alert variant="success">{msg}</Alert>}
      {err && <Alert variant="error">{err}</Alert>}

      <div className="flex gap-2 border-b border-slate-200 pb-2">
        {(
          [
            ["extraction", "Extraction & Validation"],
            ["pages", `Parsed Pages (${pagesQuery.data?.length ?? 0})`],
            ["preview", "Original File Preview"],
          ] as const
        ).map(([k, label]) => (
          <Button
            key={k}
            variant={tab === k ? "default" : "ghost"}
            size="sm"
            onClick={() => setTab(k)}
          >
            {label}
          </Button>
        ))}
        <Link href="/reviews" className="ml-auto">
          <Button variant="outline" size="sm">
            Go to Review Queue
          </Button>
        </Link>
      </div>

      {tab === "extraction" && (
        <div className="grid gap-6 lg:grid-cols-2">
          <Card>
            <CardHeader>
              <CardTitle>Extracted Fields</CardTitle>
              <CardDescription>
                Structured fields extracted by AI with confidence and page
                provenance.
              </CardDescription>
            </CardHeader>
            <CardContent>
              {(extractionQuery.data?.fields.length ?? 0) === 0 ? (
                <p className="text-sm text-slate-500">
                  No extracted fields recorded yet. Run background worker to
                  process uploaded documents.
                </p>
              ) : (
                <div className="divide-y divide-slate-100">
                  {extractionQuery.data!.fields.map((f) => (
                    <div key={f.id} className="py-2.5 text-sm">
                      <div className="flex items-center justify-between">
                        <span className="font-medium text-[#111827]">
                          {f.field_label}
                        </span>
                        <div className="flex items-center gap-1.5">
                          <Badge variant={f.is_verified ? "success" : "secondary"}>
                            {f.is_verified
                              ? "Verified"
                              : `${Math.round(f.raw_confidence * 100)}%`}
                          </Badge>
                          {f.source_page && (
                            <span className="text-xs text-slate-400">
                              p.{f.source_page}
                            </span>
                          )}
                        </div>
                      </div>
                      <p className="mt-0.5 font-mono text-xs text-slate-700">
                        {f.raw_value ?? "—"}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Deterministic Validation</CardTitle>
              <CardDescription>
                Rule checks verifying required fields, dates, and arithmetic
                integrity.
              </CardDescription>
            </CardHeader>
            <CardContent>
              {(extractionQuery.data?.validations.length ?? 0) === 0 ? (
                <p className="text-sm text-slate-500">
                  No validation checks recorded yet.
                </p>
              ) : (
                <div className="space-y-2.5">
                  {extractionQuery.data!.validations.map((v) => (
                    <div
                      key={v.id}
                      className="rounded-md border border-slate-200 p-3 text-sm"
                    >
                      <div className="flex items-center justify-between">
                        <span className="font-medium text-[#111827]">
                          {v.rule_label}
                        </span>
                        <Badge variant={v.passed ? "success" : "warning"}>
                          {v.passed ? "Pass" : v.severity}
                        </Badge>
                      </div>
                      <p className="mt-1 text-xs text-slate-600">{v.message}</p>
                    </div>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      )}

      {tab === "pages" && (
        <div className="space-y-4">
          {(pagesQuery.data?.length ?? 0) === 0 ? (
            <Alert variant="info">
              Parsed pages are not yet available. Ensure the worker has processed
              this document.
            </Alert>
          ) : (
            pagesQuery.data!.map((p) => (
              <Card key={p.id}>
                <CardHeader className="flex flex-row items-center justify-between py-3">
                  <CardTitle className="text-sm">Page {p.page_number}</CardTitle>
                  <div className="flex items-center gap-2">
                    {p.ocr_used && <Badge variant="secondary">OCR</Badge>}
                    <span className="text-xs text-slate-500">
                      {p.char_count} chars
                    </span>
                  </div>
                </CardHeader>
                <CardContent>
                  <pre className="whitespace-pre-wrap rounded bg-slate-50 p-3 text-xs text-slate-800">
                    {p.extracted_text || "(blank page)"}
                  </pre>
                </CardContent>
              </Card>
            ))
          )}
        </div>
      )}

      {tab === "preview" && (
        <Card>
          <CardContent className="p-4">
            <iframe
              title={doc.title}
              src={`/api/v1/documents/${doc.id}/download?inline=true`}
              className="h-[640px] w-full rounded border border-slate-200"
            />
          </CardContent>
        </Card>
      )}
    </div>
  );
}
