"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Download } from "lucide-react";
import { apiFetchBlob, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";

export const INLINE_PREVIEW_MIMES = new Set([
  "application/pdf",
  "image/png",
  "image/jpeg",
  "image/webp",
  "text/plain",
]);

interface DocumentFilePreviewProps {
  documentId: string;
  title: string;
  mimeType: string;
  originalFilename: string;
  heightClassName?: string;
}

export function DocumentFilePreview({
  documentId,
  title,
  mimeType,
  originalFilename,
  heightClassName = "h-[640px]",
}: DocumentFilePreviewProps) {
  const router = useRouter();
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewMime, setPreviewMime] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [pdfViewerDisabled, setPdfViewerDisabled] = useState(false);

  const canInlinePreview = INLINE_PREVIEW_MIMES.has(mimeType);
  const isPdf = (previewMime ?? mimeType) === "application/pdf";

  useEffect(() => {
    setPdfViewerDisabled(
      typeof navigator !== "undefined" && navigator.pdfViewerEnabled === false,
    );
  }, []);

  useEffect(() => {
    if (
      !documentId ||
      !activeOrgId ||
      !canInlinePreview ||
      (mimeType === "application/pdf" &&
        typeof navigator !== "undefined" &&
        navigator.pdfViewerEnabled === false)
    ) {
      return;
    }
    let active = true;
    let createdUrl: string | null = null;
    setLoading(true);
    setErrorMsg(null);
    setPreviewUrl(null);

    apiFetchBlob(`/api/v1/documents/${documentId}/download?inline=true`)
      .then(({ blob, contentType }) => {
        if (!active) return;
        createdUrl = URL.createObjectURL(blob);
        setPreviewUrl(createdUrl);
        setPreviewMime(contentType ?? mimeType);
      })
      .catch((error) => {
        if (!active) return;
        if (error instanceof ApiError && error.status === 401) {
          router.replace("/login");
          return;
        }
        setErrorMsg(
          error instanceof ApiError
            ? error.message
            : "Unable to load inline preview.",
        );
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
      setPreviewUrl(null);
    };
  }, [documentId, mimeType, activeOrgId, canInlinePreview, router]);

  async function handleDownload() {
    setErrorMsg(null);
    setDownloading(true);
    let objectUrl: string | null = null;
    try {
      const { blob, filename } = await apiFetchBlob(
        `/api/v1/documents/${documentId}/download`,
      );
      objectUrl = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = filename || originalFilename || "document";
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        router.replace("/login");
        return;
      }
      setErrorMsg(
        error instanceof ApiError ? error.message : "Failed to download file.",
      );
    } finally {
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
      }
      setDownloading(false);
    }
  }

  if (!canInlinePreview) {
    return (
      <div className="space-y-3">
        <Alert variant="info">
          Inline browser preview is restricted to PDF, plain text, and safe image
          formats ({mimeType} must be downloaded).
        </Alert>
        <Button
          variant="outline"
          size="sm"
          onClick={handleDownload}
          disabled={downloading}
        >
          <Download className="h-3.5 w-3.5" aria-hidden="true" />
          {downloading ? "Downloading..." : "Download Original File"}
        </Button>
      </div>
    );
  }

  if (isPdf && pdfViewerDisabled) {
    return (
      <div className="space-y-3">
        <Alert variant="info">
          Inline PDF preview isn&apos;t supported in this browser. Open the PDF
          to view it directly.
        </Alert>
        {errorMsg ? <Alert variant="error">{errorMsg}</Alert> : null}
        <Button
          variant="outline"
          size="sm"
          onClick={handleDownload}
          disabled={downloading}
        >
          <Download className="h-3.5 w-3.5" aria-hidden="true" />
          {downloading ? "Opening..." : "Open PDF"}
        </Button>
      </div>
    );
  }

  if (loading) {
    return (
      <div
        className={`flex ${heightClassName} items-center justify-center rounded border border-slate-200 bg-slate-50 text-sm text-slate-500`}
        role="status"
      >
        Loading preview...
      </div>
    );
  }

  if (errorMsg) {
    return (
      <div className="space-y-3">
        <Alert variant="error">{errorMsg}</Alert>
        <Button
          variant="outline"
          size="sm"
          onClick={handleDownload}
          disabled={downloading}
        >
          <Download className="h-3.5 w-3.5" aria-hidden="true" />
          {downloading ? "Downloading..." : "Download Original File"}
        </Button>
      </div>
    );
  }

  if (!previewUrl) {
    return null;
  }

  if (previewMime?.startsWith("image/")) {
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        src={previewUrl}
        alt={title}
        className="max-h-[640px] w-full rounded border border-slate-200 object-contain"
      />
    );
  }

  return (
    <iframe
      title={title}
      src={previewUrl}
      sandbox={previewMime === "application/pdf" ? undefined : ""}
      className={`${heightClassName} w-full rounded border border-slate-200`}
    />
  );
}
