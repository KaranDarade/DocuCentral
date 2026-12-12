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
import { Input } from "@/components/ui/input";
import { PasswordInput } from "@/components/ui/password-input";
import { Button } from "@/components/ui/button";
import { Alert } from "@/components/ui/alert";

const resetSchema = z.object({
  token: z.string().min(16, "A valid reset token is required."),
  new_password: z
    .string()
    .min(10, "Password must be at least 10 characters.")
    .max(128, "Password must be 128 characters or fewer."),
});

type ResetValues = z.infer<typeof resetSchema>;

function ResetPasswordForm() {
  const searchParams = useSearchParams();
  const initialToken = searchParams.get("token") ?? "";
  const [successMsg, setSuccessMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const {
    register,
    handleSubmit,
    formState: { errors, isSubmitting },
  } = useForm<ResetValues>({
    resolver: zodResolver(resetSchema),
    defaultValues: { token: initialToken, new_password: "" },
  });

  async function onSubmit(values: ResetValues) {
    setErrorMsg(null);
    setSuccessMsg(null);
    try {
      const res = await apiFetch<MessageResponse>(
        "/api/v1/auth/password-reset/confirm",
        {
          method: "POST",
          body: JSON.stringify(values),
        },
      );
      setSuccessMsg(res.message);
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError ? err.message : "Unable to reset password.",
      );
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Set a new password</CardTitle>
        <CardDescription>
          Confirm your reset token and choose a new password. All existing sessions
          will be revoked.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleSubmit(onSubmit)} className="space-y-4" noValidate>
          {errorMsg && <Alert variant="error">{errorMsg}</Alert>}
          {successMsg && <Alert variant="success">{successMsg}</Alert>}

          <div className="space-y-1.5">
            <Label htmlFor="token">Reset Token</Label>
            <Input id="token" {...register("token")} />
            {errors.token && (
              <p className="text-xs text-red-600">{errors.token.message}</p>
            )}
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="new_password">New Password</Label>
            <PasswordInput
              id="new_password"
              autoComplete="new-password"
              {...register("new_password")}
            />
            {errors.new_password && (
              <p className="text-xs text-red-600">{errors.new_password.message}</p>
            )}
          </div>

          <Button type="submit" className="w-full" disabled={isSubmitting}>
            {isSubmitting ? "Updating..." : "Reset password"}
          </Button>
        </form>

        <p className="mt-4 text-center text-sm text-slate-600">
          <Link href="/login" className="font-medium text-slate-900 hover:underline">
            Return to sign in
          </Link>
        </p>
      </CardContent>
    </Card>
  );
}

export default function ResetPasswordPage() {
  return (
    <Suspense fallback={<div className="text-sm text-slate-500">Loading...</div>}>
      <ResetPasswordForm />
    </Suspense>
  );
}
