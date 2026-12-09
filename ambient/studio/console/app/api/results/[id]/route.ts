import { NextResponse } from "next/server";
import { requireRole } from "@/lib/auth-guard";
import { deleteResultPage } from "@/lib/db/queries";
import { parsePageId } from "@/lib/mcp/results";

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
