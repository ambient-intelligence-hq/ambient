import type { NextRequest } from "next/server";
import { proxyTableFile } from "@/lib/ambient/engine";
import { requireViewer } from "@/lib/auth-guard";

// GET /api/ambient/index/collections/:id/tables/files/:file — one of a
// collection's tables as a Parquet file, for DuckDB running in the browser
// (the Tables tab). The engine's ranged response is passed through, so the
// browser never sees the engine key and can fetch only the bytes a query needs.
export async function GET(
  request: NextRequest,
  { params }: { params: Promise<{ id: string; file: string }> }
) {
  const viewer = await requireViewer();
  if (!viewer.ok) {
    return viewer.response;
  }
  const { id, file } = await params;
  const upstream = await proxyTableFile(
    id,
    file,
    request.headers.get("range"),
    viewer.scope
  );
  const headers = new Headers();
  for (const h of [
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "cache-control",
    "etag",
    "last-modified",
  ]) {
    const v = upstream.headers.get(h);
    if (v) {
      headers.set(h, v);
    }
  }
  return new Response(upstream.body, { headers, status: upstream.status });
}

// DuckDB asks for a file's size before it reads it. The engine route answers
// GET only, so ask it for the first byte and report the total from that.
export async function HEAD(
  _request: NextRequest,
  { params }: { params: Promise<{ id: string; file: string }> }
) {
  const viewer = await requireViewer();
  if (!viewer.ok) {
    return viewer.response;
  }
  const { id, file } = await params;
  const upstream = await proxyTableFile(id, file, "bytes=0-0", viewer.scope);
  await upstream.arrayBuffer();
  if (upstream.status !== 206 && upstream.status !== 200) {
    return new Response(null, { status: upstream.status });
  }
  const total =
    upstream.headers.get("content-range")?.split("/")[1] ??
    upstream.headers.get("content-length") ??
    "0";
  return new Response(null, {
    headers: {
      "accept-ranges": "bytes",
      "cache-control": upstream.headers.get("cache-control") ?? "private",
      "content-length": total,
      "content-type":
        upstream.headers.get("content-type") ?? "application/octet-stream",
    },
    status: 200,
  });
}
