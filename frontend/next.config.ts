import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  ...(process.env.NEXT_OUTPUT_STANDALONE === "true" ||
  process.platform !== "win32"
    ? { output: "standalone" as const }
    : {}),
};

export default nextConfig;
