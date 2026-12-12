import { proxyToBackend } from "@/lib/backend-proxy";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  return proxyToBackend(request);
}

export async function HEAD(request: Request) {
  return proxyToBackend(request);
}
