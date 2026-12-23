import type { NextRequest } from "next/server";
import { proxyContent } from "@/lib/ambient/engine";
import { mediaUrlFor } from "@/lib/ambient/media-url";
import { mediaViewer } from "@/lib/results/media-access";

// GET /api/ambient/files/:id/content — what a <video src> points at. When the
// video is in object storage the browser is sent there (a public or signed
// URL) and fetches the bytes itself. Otherwise the engine's ranged stream is
// proxied, so the browser never sees the engine key.
export async function GET(
  request: NextRequest,
  { params }: { params: Promise<{ id: string }> }
) {
  const { id } = await params;
  // Signed in, or a results page's key for this video (its frame sends no cookie).
  const viewer = await mediaViewer(request, id);
  if (!viewer.ok) {
    return viewer.response;
  }
  const direct = await mediaUrlFor(id, viewer.scope);
  if (direct) {
    return new Response(null, {
      headers: { "cache-control": "private, no-store", location: direct },
      status: 302,
    });
  }
  const range = request.headers.get("range");
  const upstream = await proxyContent(id, range, viewer.scope);

  // Pass through status (200/206/416) and the headers a media element needs.
  const headers = new Headers();
  for (const h of [
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "cache-control",
  ]) {
    const v = upstream.headers.get(h);
    if (v) {
      headers.set(h, v);
    }
  }
  return new Response(upstream.body, { headers, status: upstream.status });
}
