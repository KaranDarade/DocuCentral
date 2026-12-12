import type { ReactNode } from "react";
import { DocuCentralBrand } from "@/components/brand/docucentral-logo";

export default function AuthLayout({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-slate-50 px-4 py-12">
      <div className="mb-6">
        <DocuCentralBrand
          size={38}
          subtitle="Enterprise Document Intelligence"
          titleClassName="text-lg"
          subtitleClassName="text-xs"
        />
      </div>
      <div className="w-full max-w-md">{children}</div>
    </div>
  );
}
