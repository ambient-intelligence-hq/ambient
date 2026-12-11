import { NextResponse } from "next/server";
import { currentUser, requireRole, requireViewer } from "@/lib/auth-guard";
import {
  getResultPage,
  listResultFeedback,
  saveResultFeedback,
} from "@/lib/db/queries";
import { parseFeedback, parsePageId } from "@/lib/mcp/results";
import { tally } from "@/lib/results/feedback";
import { canOpen } from "@/lib/results/visibility";

type Ctx = { params: Promise<{ id: string }> };

// The page, if there is one and this viewer may open it.
async function pageFor(ctx: Ctx) {
  const id = parsePageId((await ctx.params).id);
  const page = id ? await getResultPage(id) : null;
  if (!page) {
    return null;
  }
  return canOpen(page, (await currentUser()) ?? null) === "yes" ? page : null;
}

// GET /api/results/<id>/feedback: how many people gave each verdict on each
// item, and what the person asking said themselves. No names, no comments.
export async function GET(_request: Request, ctx: Ctx) {
  const viewer = await requireViewer();
  if (!viewer.ok) {
    return viewer.response;
  }
  const page = await pageFor(ctx);
  if (!page) {
    return NextResponse.json({ error: "not found" }, { status: 404 });
  }
  const user = await currentUser();
  return NextResponse.json(tally(await listResultFeedback(page.id), user?.id));
}

// POST /api/results/<id>/feedback: { itemId, verdict, comment? } from someone
// signed in. Who they are comes from their sign-in, never from the page.
export async function POST(request: Request, ctx: Ctx) {
  const guard = await requireRole("member");
  if (!guard.ok) {
    return guard.response;
  }
  const page = await pageFor(ctx);
  if (!page) {
    return NextResponse.json({ error: "not found" }, { status: 404 });
  }
  const parsed = parseFeedback(await request.json().catch(() => null));
  if ("problem" in parsed) {
    return NextResponse.json({ error: parsed.problem }, { status: 400 });
  }
  await saveResultFeedback({
    ...parsed.feedback,
    pageId: page.id,
    userId: guard.user.id,
  });
  return NextResponse.json({ ok: true });
}
