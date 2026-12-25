import { describe, expect, it } from "vitest";
import nextConfig from "../../next.config";
import {
  buildFrontendCsp,
  buildFrontendSecurityHeaders,
  FRONTEND_SECURITY_HEADER_SOURCE,
} from "@/lib/security-headers";

describe("Frontend security headers configuration", () => {
  it("defines strict production headers without unsafe-eval", () => {
    const headers = buildFrontendSecurityHeaders(true);
    const byKey = Object.fromEntries(headers.map((h) => [h.key, h.value]));

    expect(byKey["X-Frame-Options"]).toBe("DENY");
    expect(byKey["X-Content-Type-Options"]).toBe("nosniff");
    expect(byKey["Referrer-Policy"]).toBe("strict-origin-when-cross-origin");
    expect(byKey["Permissions-Policy"]).toBe(
      "camera=(), microphone=(), geolocation=()",
    );

    const csp = byKey["Content-Security-Policy"];
    expect(csp).toContain("default-src 'self'");
    expect(csp).toContain("base-uri 'self'");
    expect(csp).toContain("form-action 'self'");
    expect(csp).toContain("frame-ancestors 'none'");
    expect(csp).toContain("frame-src 'self' blob:");
    expect(csp).toContain("object-src 'none'");
    expect(csp).toContain("img-src 'self' blob:");
    expect(csp).not.toContain("data:");
    expect(csp).toContain("script-src 'self' 'unsafe-inline'");
    expect(csp).toContain("connect-src 'self'");
    expect(csp).not.toContain("'unsafe-eval'");
  });

  it("permits HMR websocket and unsafe-eval only in non-production mode", () => {
    const devCsp = buildFrontendCsp(false);
    expect(devCsp).toContain("'unsafe-eval'");
    expect(devCsp).toContain("connect-src 'self' ws: wss:");
  });

  it("excludes /api and /api/* paths so backend preview headers remain intact", () => {
    const pattern = FRONTEND_SECURITY_HEADER_SOURCE.slice(1); // strip leading /
    const regex = new RegExp(`^/${pattern}$`);

    expect(regex.test("/")).toBe(true);
    expect(regex.test("/login")).toBe(true);
    expect(regex.test("/overview")).toBe(true);
    expect(regex.test("/documents/123")).toBe(true);
    expect(regex.test("/dev/outbox")).toBe(true);
    expect(regex.test("/api-docs")).toBe(true);

    expect(regex.test("/api")).toBe(false);
    expect(regex.test("/api/v1/documents/123/download")).toBe(false);
    expect(regex.test("/api/v1/auth/me")).toBe(false);
  });

  it("wires security headers into next.config.ts", async () => {
    expect(typeof nextConfig.headers).toBe("function");
    const rules = await nextConfig.headers!();
    expect(rules).toHaveLength(1);
    expect(rules[0].source).toBe(FRONTEND_SECURITY_HEADER_SOURCE);
    const keys = rules[0].headers.map((h) => h.key);
    expect(keys).toEqual([
      "Content-Security-Policy",
      "X-Frame-Options",
      "X-Content-Type-Options",
      "Referrer-Policy",
      "Permissions-Policy",
    ]);
  });
});
