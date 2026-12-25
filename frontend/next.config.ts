import type { NextConfig } from "next";
import {
  buildFrontendSecurityHeaders,
  FRONTEND_SECURITY_HEADER_SOURCE,
} from "./src/lib/security-headers";

const nextConfig: NextConfig = {
  ...(process.env.NEXT_OUTPUT_STANDALONE === "true" ||
  process.platform !== "win32"
    ? { output: "standalone" as const }
    : {}),
  async headers() {
    return [
      {
        source: FRONTEND_SECURITY_HEADER_SOURCE,
        headers: buildFrontendSecurityHeaders(
          process.env.NODE_ENV === "production",
        ),
      },
    ];
  },
};

export default nextConfig;
