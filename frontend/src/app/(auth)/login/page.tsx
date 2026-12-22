"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { useEffect, useRef, useState } from "react";
import { apiFetch, ApiError } from "@/lib/api-client";
import { useOrgStore } from "@/lib/stores/org-store";
import { markTabSessionActive } from "@/lib/tab-session";
import type { AuthResponse } from "@/types/api";
import { LoginTransitionOverlay } from "@/components/brand/login-transition-overlay";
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

const loginSchema = z.object({
  email: z
    .string()
    .trim()
    .min(1, "Email is required.")
    .email("Enter a valid email address."),
  password: z.string().min(1, "Password is required."),
});

type LoginFormValues = z.infer<typeof loginSchema>;

const LOGIN_TRANSITION_MS = 2000;

function resolveSafeRedirectPath(): string {
  if (typeof window === "undefined") {
    return "/overview";
  }
  const params = new URLSearchParams(window.location.search);
  const candidate = params.get("next") ?? params.get("redirect") ?? "";
  if (candidate.startsWith("/") && !candidate.startsWith("//")) {
    return candidate;
  }
  return "/overview";
}

export default function LoginPage() {
  const router = useRouter();
  const setActiveOrgId = useOrgStore((s) => s.setActiveOrgId);
  const [serverError, setServerError] = useState<string | null>(null);
  const [transitioning, setTransitioning] = useState(false);
  const timerRef = useRef<number | null>(null);
  const submittingRef = useRef(false);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    };
  }, []);

  const {
    register,
    handleSubmit,
    formState: { errors, isSubmitting },
  } = useForm<LoginFormValues>({
    resolver: zodResolver(loginSchema),
  });

  async function onSubmit(values: LoginFormValues) {
    if (submittingRef.current || transitioning) {
      return;
    }
    submittingRef.current = true;
    setServerError(null);
    try {
      const data = await apiFetch<AuthResponse>("/api/v1/auth/login", {
        method: "POST",
        body: JSON.stringify(values),
      });
      markTabSessionActive();
      setActiveOrgId(data.active_organization_id);
      setTransitioning(true);
      await new Promise<void>((resolve) => {
        timerRef.current = window.setTimeout(() => {
          timerRef.current = null;
          resolve();
        }, LOGIN_TRANSITION_MS);
      });
      router.replace(resolveSafeRedirectPath());
    } catch (err) {
      submittingRef.current = false;
      setTransitioning(false);
      setServerError(
        err instanceof ApiError ? err.message : "Unable to sign in. Please try again.",
      );
    }
  }

  return (
    <>
      <LoginTransitionOverlay visible={transitioning} />
      <Card>
      <CardHeader>
        <CardTitle>Sign in to DocuCentral</CardTitle>
        <CardDescription>
          Enter your credentials to access your organization workspace.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={handleSubmit(onSubmit)} className="space-y-4" noValidate>
          {serverError && <Alert variant="error">{serverError}</Alert>}

          <div className="space-y-1.5">
            <Label htmlFor="email">Work Email</Label>
            <Input
              id="email"
              type="email"
              autoComplete="email"
              placeholder="name@company.com"
              {...register("email")}
            />
            {errors.email && (
              <p className="text-xs text-red-600">{errors.email.message}</p>
            )}
          </div>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <Label htmlFor="password">Password</Label>
              <Link
                href="/forgot-password"
                className="text-xs font-medium text-slate-600 hover:text-slate-900"
              >
                Forgot password?
              </Link>
            </div>
            <PasswordInput
              id="password"
              autoComplete="current-password"
              {...register("password")}
            />
            {errors.password && (
              <p className="text-xs text-red-600">{errors.password.message}</p>
            )}
          </div>

          <Button
            type="submit"
            className="w-full"
            disabled={isSubmitting || transitioning}
          >
            {isSubmitting || transitioning ? "Signing in..." : "Sign in"}
          </Button>
        </form>

        <p className="mt-4 text-center text-sm text-slate-600">
          Need an account?{" "}
          <Link href="/register" className="font-medium text-slate-900 hover:underline">
            Create account
          </Link>
        </p>
      </CardContent>
    </Card>
    </>
  );
}
