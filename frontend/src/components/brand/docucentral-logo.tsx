import { cn } from "@/lib/utils";

export interface DocuCentralLogoMarkProps {
  size?: number;
  variant?: "light" | "dark";
  decorative?: boolean;
  className?: string;
}

/**
 * Reusable geometric glass-document SVG mark for DocuCentral.
 * Lightweight vector layers (no raster assets or heavy SVG blur filters).
 */
export function DocuCentralLogoMark({
  size = 36,
  variant = "light",
  decorative = false,
  className,
}: DocuCentralLogoMarkProps) {
  const isDark = variant === "dark";
  const backFill = isDark ? "#2dd4bf" : "#06b6d4";
  const frontFill = isDark ? "#0f766e" : "#0f766e";
  const glassFill = isDark ? "rgba(255, 255, 255, 0.22)" : "rgba(240, 253, 250, 0.86)";
  const glassStroke = isDark ? "rgba(153, 246, 228, 0.72)" : "rgba(13, 148, 136, 0.45)";
  const foldFill = isDark ? "rgba(45, 212, 191, 0.55)" : "rgba(20, 184, 166, 0.38)";
  const lineFill = isDark ? "#ccfbf1" : "#0f766e";

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 40 40"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={cn("shrink-0", className)}
      aria-hidden={decorative ? "true" : undefined}
      role={decorative ? undefined : "img"}
      aria-label={decorative ? undefined : "DocuCentral logo"}
      data-testid="docucentral-logo-mark"
    >
      {/* Back translucent cyan/teal document sheet */}
      <rect
        x="6"
        y="4"
        width="22"
        height="28"
        rx="4"
        fill={backFill}
        fillOpacity={isDark ? 0.28 : 0.22}
      />
      <rect
        x="6.5"
        y="4.5"
        width="21"
        height="27"
        rx="3.5"
        stroke={frontFill}
        strokeOpacity={isDark ? 0.55 : 0.28}
      />

      {/* Front glass document body with clipped top-right corner */}
      <path
        d="M12 10C12 8.34315 13.3431 7 15 7H27.1716C27.9672 7 28.7303 7.31607 29.2929 7.87868L33.1213 11.7071C33.6839 12.2697 34 13.0328 34 13.8284V33C34 34.6569 32.6569 36 31 36H15C13.3431 36 12 34.6569 12 33V10Z"
        fill={glassFill}
        stroke={glassStroke}
        strokeWidth="1.25"
      />

      {/* Translucent folded corner */}
      <path
        d="M27.5 7.2V11.5C27.5 12.6046 28.3954 13.5 29.5 13.5H33.8L27.5 7.2Z"
        fill={foldFill}
      />

      {/* Clean geometric document intelligence bars */}
      <rect x="16.5" y="17" width="12" height="2.4" rx="1.2" fill={lineFill} />
      <rect
        x="16.5"
        y="22"
        width="9"
        height="2.4"
        rx="1.2"
        fill={lineFill}
        fillOpacity="0.78"
      />
      <rect
        x="16.5"
        y="27"
        width="11"
        height="2.4"
        rx="1.2"
        fill="#0891b2"
        fillOpacity="0.85"
      />
    </svg>
  );
}

export interface DocuCentralBrandProps {
  size?: number;
  subtitle?: string;
  variant?: "light" | "dark";
  titleClassName?: string;
  subtitleClassName?: string;
  className?: string;
}

export function DocuCentralBrand({
  size = 36,
  subtitle,
  variant = "light",
  titleClassName,
  subtitleClassName,
  className,
}: DocuCentralBrandProps) {
  return (
    <div className={cn("flex items-center gap-2.5", className)}>
      <DocuCentralLogoMark size={size} variant={variant} decorative />
      <div>
        <span
          className={cn(
            "block font-semibold tracking-tight",
            variant === "dark" ? "text-white" : "text-[#111827]",
            titleClassName,
          )}
        >
          DocuCentral
        </span>
        {subtitle && (
          <span
            className={cn(
              "block",
              variant === "dark" ? "text-slate-300" : "text-slate-500",
              subtitleClassName,
            )}
          >
            {subtitle}
          </span>
        )}
      </div>
    </div>
  );
}
