"use client";

import { DocuCentralLogoMark } from "@/components/brand/docucentral-logo";

export interface LoginTransitionOverlayProps {
  visible: boolean;
}

/**
 * Full-screen branded transition displayed strictly after successful authentication.
 * Respects `prefers-reduced-motion` via Tailwind `motion-reduce:` utilities.
 */
export function LoginTransitionOverlay({ visible }: LoginTransitionOverlayProps) {
  if (!visible) {
    return null;
  }

  return (
    <div
      role="status"
      aria-live="polite"
      aria-label="Preparing your workspace"
      data-testid="login-loading-overlay"
      className="fixed inset-0 z-50 flex flex-col items-center justify-center bg-slate-50/95 px-6 text-center transition-opacity duration-300 motion-reduce:transition-none"
    >
      <div className="flex flex-col items-center gap-5">
        <div className="relative flex h-24 w-24 items-center justify-center rounded-2xl border border-teal-200/80 bg-white shadow-sm">
          <DocuCentralLogoMark size={56} decorative />
        </div>

        <div className="space-y-1">
          <p className="text-lg font-semibold tracking-tight text-[#111827]">
            DocuCentral
          </p>
          <p className="text-sm font-medium text-slate-600">
            Preparing your workspace...
          </p>
        </div>

        <div
          className="flex items-center gap-2"
          aria-hidden="true"
        >
          <span className="h-2 w-2 rounded-full bg-[#0F766E] animate-pulse motion-reduce:animate-none" />
          <span className="h-2 w-2 rounded-full bg-[#0d9488] animate-pulse [animation-delay:200ms] motion-reduce:animate-none" />
          <span className="h-2 w-2 rounded-full bg-[#06b6d4] animate-pulse [animation-delay:400ms] motion-reduce:animate-none" />
        </div>
      </div>
    </div>
  );
}
