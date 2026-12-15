import { NextResponse } from "next/server";
import { requireRole } from "@/lib/auth-guard";
import { deleteResultPage, setResultVisibility } from "@/lib/db/queries";
import { parsePageId } from "@/lib/mcp/results";
import { parseVisibility } from "@/lib/results/visibility";

// DELETE /api/results/<id>: delete a results page. Your own; an admin may
// delete any. Its link stops working at once.
export async function DELETE(
  _request: Request,
  { params }: { params: Promise<{ id: string }> }
) {
  const guard = await requireRole("member");
  if (!guard.ok) {
    return guard.response;
  }
  const id = parsePageId((await params).id);
  const deleted =
    id !== null &&
    (await deleteResultPage(
      id,
      guard.user.role === "admin" ? undefined : guard.user.id
    ));
  return deleted
    ? new Response(null, { status: 204 })
    : NextResponse.json({ error: "not found" }, { status: 404 });
}

// PATCH /api/results/<id>: { visibility } changes who may open your page.
// Only its owner; the link stays the same.
export async function PATCH(
  request: Request,
  { params }: { params: Promise<{ id: string }> }
) {
  const guard = await requireRole("member");
  if (!guard.ok) {
    return guard.response;
  }
  const id = parsePageId((await params).id);
  const body = (await request.json().catch(() => null)) as {
    visibility?: unknown;
  } | null;
  const visibility = parseVisibility(body?.visibility);
  if (!visibility) {
    return NextResponse.json(
      { error: "visibility is private, members or link" },
      { status: 400 }
    );
  }
  const changed =
    id !== null && (await setResultVisibility(id, guard.user.id, visibility));
  return changed
    ? NextResponse.json({ visibility })
    : NextResponse.json({ error: "not found" }, { status: 404 });
}
