"use client";

import Link from "next/link";
import { Suspense, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { apiFetch, ApiError } from "@/lib/api-client";
import type { MessageResponse } from "@/types/api";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { PasswordInput } from "@/components/ui/password-input";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";

const resetSchema = z
  .object({
    new_password: z
      .string()
      .min(10, "Password must be at least 10 characters.")
      .max(128, "Password must be 128 characters or fewer."),
    confirm_password: z.string().min(1, "Please confirm your new password."),
  })
  .refine((data) => data.new_password === data.confirm_password, {
    message: "Passwords do not match.",
    path: ["confirm_password"],
  });

type ResetValues = z.infer<typeof resetSchema>;

function ResetPasswordForm() {
  const searchParams = useSearchParams();
  const token = (searchParams.get("token") ?? "").trim();
  const [successMsg, setSuccessMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const {
    register,
    handleSubmit,
    formState: { errors, isSubmitting },
  } = useForm<ResetValues>({
    resolver: zodResolver(resetSchema),
    defaultValues: { new_password: "", confirm_password: "" },
  });

  async function onSubmit(values: ResetValues) {
    if (!token || isSubmitting) return;
    setErrorMsg(null);
    setSuccessMsg(null);
    try {
      const res = await apiFetch<MessageResponse>(
        "/api/v1/auth/password-reset/confirm",
        {
          method: "POST",
          body: JSON.stringify({
            token,
            new_password: values.new_password,
          }),
        },
      );
      setSuccessMsg(res.message);
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError
          ? err.message
          : "Unable to reset password. Your link may have expired.",
      );
    }
  }

  if (!token) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>Set a new password</CardTitle>
          <CardDescription>
            This password reset link is missing or invalid.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <Alert variant="error">
            Invalid or missing password reset link. Please request a new reset
            email.
          </Alert>
          <div className="flex flex-col gap-2 text-center text-sm">
            <Link
              href="/forgot-password"
              className="font-medium text-slate-900 hover:underline"
            >
              Request a new reset link
            </Link>
            <Link
              href="/login"
              className="text-slate-600 hover:text-slate-900 hover:underline"
            >
              Return to sign in
            </Link>
          </div>
        </CardContent>
      </Card>
    );
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Set a new password</CardTitle>
        <CardDescription>
          Choose a new password for your account. All existing sessions will be
          revoked.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {successMsg ? (
          <div className="space-y-4">
            <Alert variant="success">{successMsg}</Alert>
            <p className="text-center text-sm text-slate-600">
              <Link
                href="/login"
                className="font-medium text-slate-900 hover:underline"
              >
                Sign in with your new password
              </Link>
            </p>
          </div>
        ) : (
          <>
            <form
              onSubmit={handleSubmit(onSubmit)}
              className="space-y-4"
              noValidate
            >
              {errorMsg && (
                <Alert variant="error">
                  <div className="space-y-1">
                    <p>{errorMsg}</p>
                    <p>
                      <Link
                        href="/forgot-password"
                        className="font-medium underline"
                      >
                        Request a new reset link
                      </Link>
                    </p>
                  </div>
                </Alert>
              )}

              <div className="space-y-1.5">
                <Label htmlFor="new_password">New Password</Label>
                <PasswordInput
                  id="new_password"
                  autoComplete="new-password"
                  {...register("new_password")}
                />
                {errors.new_password && (
                  <p className="text-xs text-red-600">
                    {errors.new_password.message}
                  </p>
                )}
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="confirm_password">Confirm New Password</Label>
                <PasswordInput
                  id="confirm_password"
                  autoComplete="new-password"
                  {...register("confirm_password")}
                />
                {errors.confirm_password && (
                  <p className="text-xs text-red-600">
                    {errors.confirm_password.message}
                  </p>
                )}
              </div>

              <Button type="submit" className="w-full" disabled={isSubmitting}>
                {isSubmitting ? "Updating..." : "Reset password"}
              </Button>
            </form>

            <p className="mt-4 text-center text-sm text-slate-600">
              <Link
                href="/login"
                className="font-medium text-slate-900 hover:underline"
              >
                Return to sign in
              </Link>
            </p>
          </>
        )}
      </CardContent>
    </Card>
  );
}

export default function ResetPasswordPage() {
  return (
    <Suspense
      fallback={<div className="text-sm text-slate-500">Loading...</div>}
    >
      <ResetPasswordForm />
    </Suspense>
  );
}
