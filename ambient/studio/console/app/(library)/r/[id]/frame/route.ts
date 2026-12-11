import { mediaUrlFor } from "@/lib/ambient/media-url";
import { getResultPage } from "@/lib/db/queries";
import { parsePageId } from "@/lib/mcp/results";
import {
  askedFromFrame,
  frameDocument,
  frameHeaders,
  storageSource,
} from "@/lib/results/frame";
import { frameKeyOk } from "@/lib/results/frame-key";
import { originFor } from "@/lib/site";

// GET /r/<id>/frame: the agent's own HTML for a results page, as a sealed
// document (lib/results/frame.ts). Shown inside the page at /r/<id>; asked for as
// a tab of its own it is refused.
export async function GET(
  request: Request,
  { params }: { params: Promise<{ id: string }> }
) {
  if (!askedFromFrame(request.headers)) {
    return new Response("This is shown inside its results page.", {
      status: 403,
    });
  }
  const id = parsePageId((await params).id);
  const row = id ? await getResultPage(id) : null;
  const html = row?.content.page?.html;
  if (!(row && html)) {
    return new Response("Not found", { status: 404 });
  }
  // The frame is asked for without the viewer's sign-in (it is sealed), so
  // it is served only with the key the Studio page made for a viewer it
  // checked.
  if (
    !frameKeyOk(
      row.id,
      new URL(request.url).searchParams.get("k"),
      process.env.AUTH_SECRET ?? ""
    )
  ) {
    return new Response("Not found", { status: 404 });
  }
  // The page may play its own moments, from wherever those videos are stored,
  // as someone who is not signed in would be given them.
  const videos = [
    ...new Set(
      row.content.groups.flatMap((g) => g.moments.map((m) => m.videoId))
    ),
  ];
  const stored = await Promise.all(
    videos.map(async (v) => storageSource(await mediaUrlFor(v, "public")))
  );
  const storage = [...new Set(stored.filter((s): s is string => s !== null))];
  return new Response(frameDocument(html), {
    headers: frameHeaders(originFor(request.headers), storage),
  });
}
