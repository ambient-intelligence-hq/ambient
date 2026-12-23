import type { NextRequest } from "next/server";
import { proxyThumbnail } from "@/lib/ambient/engine";
import { mediaViewer } from "@/lib/results/media-access";

// GET /api/ambient/files/:id/thumbnail?t=12.5 — a still image for an <img>:
// the video's poster, or the frame at t seconds. The engine made these when it
// indexed the video, so this is a small image and no video is loaded. When the
// image is in object storage the browser is sent there.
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
  const t = request.nextUrl.searchParams.get("t");
  if (t !== null && !/^\d+(\.\d+)?$/.test(t)) {
    return new Response(null, { status: 400 });
  }
  let upstream: Response;
  try {
    upstream = await proxyThumbnail(id, t, viewer.scope);
  } catch {
    return new Response(null, { status: 502 });
  }
  const location = upstream.headers.get("location");
  if (upstream.status >= 300 && upstream.status < 400 && location) {
    return new Response(null, {
      headers: { "cache-control": "private, max-age=600", location },
      status: 302,
    });
  }
  if (!upstream.ok) {
    return new Response(null, { status: upstream.status });
  }
  return new Response(upstream.body, {
    headers: {
      "cache-control":
        upstream.headers.get("cache-control") ?? "private, max-age=86400",
      "content-type": upstream.headers.get("content-type") ?? "image/jpeg",
    },
    status: 200,
  });
}
