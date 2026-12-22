"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, Download, RefreshCw } from "lucide-react";
import { apiFetch, apiFetchBlob, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  DocumentDetailResponse,
  DocumentExtractionResponse,
  DocumentPageResponse,
  OrganizationResponse,
} from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Button, buttonVariants } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Alert } from "@/components/ui/alert";
import { DocumentFilePreview } from "@/components/documents/document-file-preview";

export default function DocumentDetailPage() {
  const params = useParams<{ id: string }>();
  const router = useRouter();
  const queryClient = useQueryClient();
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const docId = params.id;

  const [tab, setTab] = useState<"pages" | "extraction" | "preview">("extraction");
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [archiveConfirmOpen, setArchiveConfirmOpen] = useState(false);
  const [archiving, setArchiving] = useState(false);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });
  const canWrite =
    orgQuery.data?.role === "admin" || orgQuery.data?.role === "reviewer";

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

  useEffect(() => {
    if (!archiveConfirmOpen) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !archiving) {
        setArchiveConfirmOpen(false);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [archiveConfirmOpen, archiving]);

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

  async function handleConfirmDelete() {
    if (archiving) return;
    setErr(null);
    setArchiving(true);
    try {
      await apiFetch(`/api/v1/documents/${docId}`, { method: "DELETE" });
      await queryClient.invalidateQueries({ queryKey: ["org", "documents"] });
      await queryClient.invalidateQueries({ queryKey: ["org", "reviews"] });
      setArchiveConfirmOpen(false);
      router.replace("/documents");
    } catch (error) {
      setErr(
        error instanceof ApiError ? error.message : "Failed to archive document.",
      );
      setArchiveConfirmOpen(false);
    } finally {
      setArchiving(false);
    }
  }

  if (!activeOrgId || detailQuery.isLoading) {
    return (
      <p className="text-sm text-slate-500" role="status">
        Loading document...
      </p>
    );
  }

  const doc = detailQuery.data ?? null;
  if (detailQuery.isError || !doc) {
    return <Alert variant="error">Document not found or inaccessible.</Alert>;
  }

  async function handleDownload() {
    if (!doc) return;
    setErr(null);
    setDownloading(true);
    let objectUrl: string | null = null;
    try {
      const { blob, filename } = await apiFetchBlob(
        `/api/v1/documents/${doc.id}/download`,
      );
      objectUrl = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = filename || doc.original_filename || "document";
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        router.replace("/login");
        return;
      }
      setErr(
        error instanceof ApiError
          ? error.message
          : "Failed to download document.",
      );
    } finally {
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
      }
      setDownloading(false);
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 max-w-full">
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="min-w-0 max-w-full break-words [overflow-wrap:anywhere] text-xl font-semibold text-[#111827]">
              {doc.title}
            </h1>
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
          <p className="break-words [overflow-wrap:anywhere] text-xs text-slate-500">
            {doc.original_filename} · {doc.mime_type} ·{" "}
            {(doc.size_bytes / 1024).toFixed(1)} KB
            {doc.document_type_slug ? ` · Type: ${doc.document_type_slug}` : ""}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2.5 sm:shrink-0">
          <Button
            variant="outline"
            size="sm"
            onClick={handleDownload}
            disabled={downloading}
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            {downloading ? "Downloading..." : "Download"}
          </Button>
          {canWrite && (
            <>
              <Button variant="outline" size="sm" onClick={handleReprocess}>
                <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
                Reprocess
              </Button>
              <Button
                variant="destructive"
                size="sm"
                onClick={() => setArchiveConfirmOpen(true)}
                disabled={archiving}
              >
                <Archive className="h-3.5 w-3.5" aria-hidden="true" />
                Archive
              </Button>
            </>
          )}
        </div>
      </div>

      {msg && <Alert variant="success">{msg}</Alert>}
      {err && <Alert variant="error">{err}</Alert>}

      {archiveConfirmOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-[#111827]/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="archive-dialog-title"
        >
          <Card className="max-h-[90dvh] w-full max-w-md overflow-y-auto border-slate-300 shadow-lg">
            <CardHeader>
              <CardTitle id="archive-dialog-title">Archive Document?</CardTitle>
              <CardDescription>
                This will remove the document from active repositories, search
                indexes, and pending review queues.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="rounded border border-slate-200 bg-slate-50 p-3 text-xs text-slate-700">
                <p className="break-words [overflow-wrap:anywhere] font-semibold text-[#111827]">{doc.title}</p>
                <p className="mt-0.5 break-all text-slate-500">{doc.original_filename}</p>
              </div>
              <div className="flex justify-end gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => setArchiveConfirmOpen(false)}
                  disabled={archiving}
                  autoFocus
                >
                  Cancel
                </Button>
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  onClick={handleConfirmDelete}
                  disabled={archiving}
                >
                  {archiving ? "Archiving..." : "Confirm Archive"}
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 pb-2">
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
        <Link
          href="/reviews"
          className={buttonVariants({
            variant: "outline",
            size: "sm",
            className: "sm:ml-auto",
          })}
        >
          Go to Review Queue
        </Link>
      </div>

      {tab === "extraction" && (
        <div className="grid gap-6 lg:grid-cols-2">
          <Card className="min-w-0">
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
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium text-[#111827]">
                          {f.field_label}
                        </span>
                        <div className="flex shrink-0 items-center gap-1.5">
                          <Badge variant={f.is_verified ? "success" : "secondary"}>
                            {f.is_verified
                              ? "Verified"
                              : f.calibrated_confidence !== null
                                ? `${Math.round(f.calibrated_confidence * 100)}% cal`
                                : `${Math.round(f.raw_confidence * 100)}% raw`}
                          </Badge>
                          {f.source_page && (
                            <span className="text-xs text-slate-400">
                              p.{f.source_page}
                            </span>
                          )}
                        </div>
                      </div>
                      <p className="mt-0.5 font-mono text-xs text-slate-700 break-words">
                        {f.raw_value ?? "—"}
                      </p>
                    </div>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>

          <Card className="min-w-0">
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
                      <div className="flex items-center justify-between gap-2">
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
                  <pre className="whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded bg-slate-50 p-3 text-xs text-slate-800">
                    {p.extracted_text || "(blank page)"}
                  </pre>
                </CardContent>
              </Card>
            ))
          )}
        </div>
      )}

      {tab === "preview" && (
        <Card className="min-w-0">
          <CardContent className="p-3 sm:p-4">
            <DocumentFilePreview
              documentId={doc.id}
              title={doc.title}
              mimeType={doc.mime_type}
              originalFilename={doc.original_filename}
              heightClassName="h-[52vh] min-h-[300px] sm:h-[640px]"
            />
          </CardContent>
        </Card>
      )}
    </div>
  );
}
