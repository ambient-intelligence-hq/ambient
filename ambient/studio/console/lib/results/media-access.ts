// Who may load a video's bytes or stills, for the file routes: a valid media
// key for this video (from a results page's frame, which sends no cookie)
// grants the scope it was made with; without one, the usual sign-in check.

import type { NextRequest } from "next/server";
import type { EngineScope } from "@/lib/ambient/engine-auth";
import { requireViewer } from "@/lib/auth-guard";
import { mediaKeyScope } from "@/lib/results/media-key";

export async function mediaViewer(
  request: NextRequest,
  videoId: string
): Promise<{ ok: true; scope: EngineScope } | { ok: false; response: Response }> {
  const key = request.nextUrl.searchParams.get("k");
  if (key) {
    const granted = mediaKeyScope(videoId, key, process.env.AUTH_SECRET ?? "");
    if (granted) {
      return { ok: true, scope: granted.scope };
    }
  }
  const viewer = await requireViewer();
  return viewer.ok ? { ok: true, scope: viewer.scope } : viewer;
}
