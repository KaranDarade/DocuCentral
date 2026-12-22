"use client";

import { Suspense, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import { markTabSessionActive } from "@/lib/tab-session";
import type { InvitePreviewResponse, MemberResponse } from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";
import { DocuCentralBrand } from "@/components/brand/docucentral-logo";
import { Badge } from "@/components/ui/badge";

function AcceptInviteContent() {
  const params = useSearchParams();
  const router = useRouter();
  const queryClient = useQueryClient();
  const setActiveOrgId = useOrgStore((s) => s.setActiveOrgId);
  const token = params.get("token") ?? "";

  const [acceptError, setAcceptError] = useState<string | null>(null);
  const [accepting, setAccepting] = useState(false);

  const previewQuery = useQuery({
    queryKey: ["invite", "preview", token],
    queryFn: () =>
      apiFetch<InvitePreviewResponse>(
        `/api/v1/organizations/invites/preview?token=${encodeURIComponent(token)}`,
      ),
    enabled: token.length >= 16,
  });

  async function handleAccept() {
    setAcceptError(null);
    setAccepting(true);
    try {
      await apiFetch<MemberResponse>("/api/v1/organizations/invites/accept", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      markTabSessionActive();
      if (previewQuery.data) {
        setActiveOrgId(previewQuery.data.organization_id);
      }
      await queryClient.invalidateQueries({ queryKey: ["organizations"] });
      router.replace("/overview");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setAcceptError("Please sign in first using the invited email address.");
      } else {
        setAcceptError(
          err instanceof ApiError
            ? err.message
            : "Unable to accept invitation.",
        );
      }
    } finally {
      setAccepting(false);
    }
  }

  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-slate-50 p-4">
      <div className="mb-6">
        <DocuCentralBrand
          size={36}
          subtitle="Enterprise Document Intelligence"
          titleClassName="text-base"
          subtitleClassName="text-xs"
        />
      </div>
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle>Organization Invitation</CardTitle>
          <CardDescription>
            Accept your workspace invitation on DocuCentral.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {!token || token.length < 16 ? (
            <Alert variant="error">Invitation token is missing or invalid.</Alert>
          ) : previewQuery.isLoading ? (
            <p className="text-sm text-slate-500">Verifying invitation...</p>
          ) : previewQuery.isError || !previewQuery.data ? (
            <Alert variant="error">
              {previewQuery.error instanceof ApiError
                ? previewQuery.error.message
                : "This invitation is invalid, revoked, or expired."}
            </Alert>
          ) : (
            <>
              <div className="rounded-md border border-slate-200 bg-slate-50 p-3 text-sm space-y-1">
                <p className="break-words font-semibold text-[#111827]">
                  {previewQuery.data.organization_name}
                </p>
                <p className="break-words text-slate-600">
                  Invited email: <strong className="break-all">{previewQuery.data.email}</strong>
                </p>
                <div className="flex items-center gap-2 pt-1">
                  <span className="text-slate-600">Assigned role:</span>
                  <Badge variant="secondary" className="capitalize">
                    {previewQuery.data.role}
                  </Badge>
                </div>
              </div>

              {acceptError && <Alert variant="error">{acceptError}</Alert>}

              <Button
                className="w-full"
                onClick={handleAccept}
                disabled={accepting}
              >
                {accepting ? "Accepting..." : "Accept Invitation"}
              </Button>
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500">
                <Link href="/login" className="hover:underline">
                  Sign in with invited account
                </Link>
                <Link href="/register" className="hover:underline">
                  Create account
                </Link>
              </div>
            </>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

export default function AcceptInvitePage() {
  return (
    <Suspense
      fallback={
        <div className="flex min-h-screen items-center justify-center bg-slate-50">
          <p className="text-sm text-slate-500">Loading invitation...</p>
        </div>
      }
    >
      <AcceptInviteContent />
    </Suspense>
  );
}
