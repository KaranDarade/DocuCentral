"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, RefreshCw, Trash2 } from "lucide-react";
import { apiFetch, apiFetchBlob, ApiError } from "@/lib/api-client";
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
  const [downloading, setDownloading] = useState(false);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewMime, setPreviewMime] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  const INLINE_PREVIEW_MIMES = new Set([
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "text/plain",
  ]);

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

  const doc = detailQuery.data ?? null;
  const canInlinePreview = Boolean(doc && INLINE_PREVIEW_MIMES.has(doc.mime_type));

  useEffect(() => {
    if (tab !== "preview" || !doc || !activeOrgId || !canInlinePreview) {
      return;
    }
    let active = true;
    let createdUrl: string | null = null;
    setPreviewLoading(true);
    setPreviewError(null);
    setPreviewUrl(null);

    apiFetchBlob(`/api/v1/documents/${doc.id}/download?inline=true`)
      .then(({ blob, contentType }) => {
        if (!active) return;
        createdUrl = URL.createObjectURL(blob);
        setPreviewUrl(createdUrl);
        setPreviewMime(contentType ?? doc.mime_type);
      })
      .catch((error) => {
        if (!active) return;
        if (error instanceof ApiError && error.status === 401) {
          router.replace("/login");
          return;
        }
        setPreviewError(
          error instanceof ApiError
            ? error.message
            : "Unable to load inline preview.",
        );
      })
      .finally(() => {
        if (active) setPreviewLoading(false);
      });

    return () => {
      active = false;
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
      setPreviewUrl(null);
    };
  }, [tab, doc, activeOrgId, canInlinePreview, router]);

  if (detailQuery.isLoading) {
    return <p className="text-sm text-slate-500">Loading document...</p>;
  }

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
          <Button
            variant="outline"
            size="sm"
            onClick={handleDownload}
            disabled={downloading}
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            {downloading ? "Downloading..." : "Download"}
          </Button>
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
            {!canInlinePreview ? (
              <div className="space-y-3">
                <Alert variant="info">
                  Inline browser preview is restricted to PDF, plain text, and
                  safe image formats ({doc.mime_type} must be downloaded).
                </Alert>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={handleDownload}
                  disabled={downloading}
                >
                  <Download className="h-3.5 w-3.5" aria-hidden="true" />
                  Download Original File
                </Button>
              </div>
            ) : previewLoading ? (
              <p className="text-sm text-slate-500">Loading preview...</p>
            ) : previewError ? (
              <Alert variant="error">{previewError}</Alert>
            ) : previewUrl && previewMime?.startsWith("image/") ? (
              // eslint-disable-next-line @next/next/no-img-element
              <img
                src={previewUrl}
                alt={doc.title}
                className="max-h-[640px] rounded border border-slate-200 object-contain"
              />
            ) : previewUrl ? (
              <iframe
                title={doc.title}
                src={previewUrl}
                sandbox={previewMime === "application/pdf" ? undefined : ""}
                className="h-[640px] w-full rounded border border-slate-200"
              />
            ) : null}
          </CardContent>
        </Card>
      )}
    </div>
  );
}
