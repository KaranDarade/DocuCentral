import type { ReactNode } from "react";
import { ShieldCheck } from "lucide-react";

export default function AuthLayout({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-slate-50 px-4 py-12">
      <div className="mb-6 flex items-center gap-2.5">
        <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-slate-900 text-white">
          <ShieldCheck className="h-5 w-5" aria-hidden="true" />
        </div>
        <div>
          <span className="block text-lg font-semibold tracking-tight text-slate-900">
            DocuCentral
          </span>
          <span className="block text-xs text-slate-500">
            Enterprise Document Intelligence
          </span>
        </div>
      </div>
      <div className="w-full max-w-md">{children}</div>
    </div>
  );
}
