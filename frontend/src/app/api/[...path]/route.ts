import { proxyToBackend } from "@/lib/backend-proxy";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function GET(request: Request) {
  return proxyToBackend(request);
}

export async function POST(request: Request) {
  return proxyToBackend(request);
}

export async function PUT(request: Request) {
  return proxyToBackend(request);
}

export async function PATCH(request: Request) {
  return proxyToBackend(request);
}

export async function DELETE(request: Request) {
  return proxyToBackend(request);
}

export async function HEAD(request: Request) {
  return proxyToBackend(request);
}

export async function OPTIONS(request: Request) {
  return proxyToBackend(request);
}
