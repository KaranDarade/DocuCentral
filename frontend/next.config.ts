import type { NextConfig } from "next";

const backendInternalUrl =
  process.env.BACKEND_INTERNAL_URL || "http://localhost:8000";

const nextConfig: NextConfig = {
  ...(process.env.NEXT_OUTPUT_STANDALONE === "true" ||
  process.platform !== "win32"
    ? { output: "standalone" as const }
    : {}),
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        destination: `${backendInternalUrl}/api/:path*`,
      },
      {
        source: "/health",
        destination: `${backendInternalUrl}/health`,
      },
      {
        source: "/health/:path*",
        destination: `${backendInternalUrl}/health/:path*`,
      },
    ];
  },
};

export default nextConfig;
