export const FRONTEND_SECURITY_HEADER_SOURCE = "/((?!api(?:/|$)).*)";

export interface SecurityHeaderEntry {
  key: string;
  value: string;
}

export function buildFrontendCsp(isProduction: boolean): string {
  const scriptSrc = isProduction
    ? "'self' 'unsafe-inline'"
    : "'self' 'unsafe-inline' 'unsafe-eval'";
  const connectSrc = isProduction ? "'self'" : "'self' ws: wss:";

  return [
    "default-src 'self'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "frame-src 'self' blob:",
    "object-src 'none'",
    "img-src 'self' blob:",
    "font-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    `script-src ${scriptSrc}`,
    `connect-src ${connectSrc}`,
  ].join("; ");
}

export function buildFrontendSecurityHeaders(
  isProduction: boolean = process.env.NODE_ENV === "production",
): SecurityHeaderEntry[] {
  return [
    {
      key: "Content-Security-Policy",
      value: buildFrontendCsp(isProduction),
    },
    {
      key: "X-Frame-Options",
      value: "DENY",
    },
    {
      key: "X-Content-Type-Options",
      value: "nosniff",
    },
    {
      key: "Referrer-Policy",
      value: "strict-origin-when-cross-origin",
    },
    {
      key: "Permissions-Policy",
      value: "camera=(), microphone=(), geolocation=()",
    },
  ];
}
