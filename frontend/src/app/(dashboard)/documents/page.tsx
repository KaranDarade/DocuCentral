"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Search, Upload } from "lucide-react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import type {
  DocumentListResponse,
  DocumentResponse,
  OrganizationResponse,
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
import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";

export default function DocumentsPage() {
  const activeOrgId = useOrgStore((s) => s.activeOrgId);
  const queryClient = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [customTitle, setCustomTitle] = useState("");
  const [uploading, setUploading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);

  const orgQuery = useQuery({
    queryKey: ["org", "current", activeOrgId],
    queryFn: () =>
      apiFetch<OrganizationResponse>("/api/v1/organizations/current"),
    enabled: Boolean(activeOrgId),
  });
  const canUpload =
    orgQuery.data?.role === "admin" || orgQuery.data?.role === "reviewer";

  const docsQuery = useQuery({
    queryKey: ["org", "documents", activeOrgId, searchQuery, statusFilter],
    queryFn: () => {
      const qs = new URLSearchParams();
      if (searchQuery.trim()) qs.set("q", searchQuery.trim());
      if (statusFilter) qs.set("status", statusFilter);
      return apiFetch<DocumentListResponse>(`/api/v1/documents?${qs.toString()}`);
    },
    enabled: Boolean(activeOrgId),
  });

  async function handleUpload(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedFile) {
      setErrorMsg("Please select a file to upload.");
      return;
    }
    setErrorMsg(null);
    setSuccessMsg(null);
    setUploading(true);
    try {
      const fd = new FormData();
      fd.append("file", selectedFile);
      if (customTitle.trim()) {
        fd.append("title", customTitle.trim());
      }
      const created = await apiFetch<DocumentResponse>("/api/v1/documents", {
        method: "POST",
        body: fd,
      });
      setSelectedFile(null);
      setCustomTitle("");
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
      setSuccessMsg(`Uploaded "${created.title}" and queued background processing.`);
      await queryClient.invalidateQueries({ queryKey: ["org", "documents"] });
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError ? err.message : "Failed to upload document.",
      );
    } finally {
      setUploading(false);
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
        <h1 className="text-xl font-semibold text-[#111827]">Documents</h1>
        <p className="text-sm text-slate-600">
          Upload enterprise documents (PDF, DOCX, XLSX, PPTX, images, text) for
          automated parsing, extraction, validation, and RAG indexing.
        </p>
      </div>

      {errorMsg && <Alert variant="error">{errorMsg}</Alert>}
      {successMsg && <Alert variant="success">{successMsg}</Alert>}

      {canUpload && (
        <Card>
          <CardHeader>
            <CardTitle>Upload Document</CardTitle>
            <CardDescription>
              Files undergo magic-byte inspection, SHA-256 verification, and
              two-phase transactional ingestion.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form
              onSubmit={handleUpload}
              className="flex flex-wrap items-end gap-3"
            >
              <div className="w-full space-y-1.5 sm:min-w-[220px] sm:flex-1">
                <Label htmlFor="doc-file">Document File</Label>
                <Input
                  ref={fileInputRef}
                  id="doc-file"
                  type="file"
                  onChange={(e) => setSelectedFile(e.target.files?.[0] ?? null)}
                  required
                />
              </div>
              <div className="w-full space-y-1.5 sm:min-w-[200px] sm:flex-1">
                <Label htmlFor="doc-title">Title (optional)</Label>
                <Input
                  id="doc-title"
                  placeholder="e.g., Q4 Cloud Hosting Invoice"
                  value={customTitle}
                  onChange={(e) => setCustomTitle(e.target.value)}
                />
              </div>
              <Button type="submit" disabled={uploading || !selectedFile}>
                <Upload className="h-4 w-4" aria-hidden="true" />
                {uploading ? "Uploading..." : "Upload Document"}
              </Button>
            </form>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <CardTitle>
              Repository ({docsQuery.data?.total ?? 0})
            </CardTitle>
            <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
              <div className="relative w-full sm:w-56">
                <Search
                  className="pointer-events-none absolute top-2.5 left-2.5 h-4 w-4 text-slate-400"
                  aria-hidden="true"
                />
                <Input
                  aria-label="Search documents"
                  placeholder="Search title or filename..."
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  className="h-9 w-full pl-8"
                />
              </div>
              <select
                aria-label="Filter by status"
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
                className="h-9 w-full rounded-md border border-slate-300 bg-white px-2.5 text-sm sm:w-auto"
              >
                <option value="">All statuses</option>
                <option value="uploaded">Uploaded</option>
                <option value="parsed">Parsed</option>
                <option value="needs_review">Needs review</option>
                <option value="validated">Validated</option>
                <option value="approved">Approved</option>
                <option value="rejected">Rejected</option>
              </select>
            </div>
          </div>
        </CardHeader>
        <CardContent>
          {docsQuery.isLoading ? (
            <p className="text-sm text-slate-500">Loading documents...</p>
          ) : (docsQuery.data?.items.length ?? 0) === 0 ? (
            <p className="text-sm text-slate-500">No matching documents found.</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead className="border-b border-slate-200 text-xs text-slate-500 uppercase">
                  <tr>
                    <th className="py-2 pr-4">Title</th>
                    <th className="py-2 pr-4">Type</th>
                    <th className="py-2 pr-4">Status</th>
                    <th className="py-2 pr-4">Size</th>
                    <th className="py-2 pr-4">Created</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {docsQuery.data!.items.map((d) => (
                    <tr key={d.id} className="hover:bg-slate-50">
                      <td className="py-2.5 pr-4">
                        <Link
                          href={`/documents/${d.id}`}
                          className="font-medium text-[#0F766E] hover:underline"
                        >
                          {d.title}
                        </Link>
                        <p className="text-xs text-slate-500">
                          {d.original_filename}
                        </p>
                      </td>
                      <td className="py-2.5 pr-4 text-xs text-slate-600">
                        {d.document_type_slug ?? "unclassified"}
                      </td>
                      <td className="py-2.5 pr-4">
                        <Badge
                          variant={
                            d.status === "approved" || d.status === "validated"
                              ? "success"
                              : d.status === "needs_review"
                                ? "warning"
                                : "secondary"
                          }
                        >
                          {d.status}
                        </Badge>
                      </td>
                      <td className="py-2.5 pr-4 text-xs text-slate-600">
                        {(d.size_bytes / 1024).toFixed(1)} KB
                      </td>
                      <td className="py-2.5 pr-4 text-xs text-slate-500">
                        {new Date(d.created_at).toLocaleString()}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
