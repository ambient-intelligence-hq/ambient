import { NextResponse } from "next/server";
import { deleteFile, EngineError } from "@/lib/ambient/engine";
import { requireRole } from "@/lib/auth-guard";

// DELETE /api/ambient/files/:id — remove a video from the library: its row,
// its index entries (so search and the agent stop returning it) and the
// engine's stored copies. Admins only. It can't be undone.
export async function DELETE(
  _request: Request,
  { params }: { params: Promise<{ id: string }> }
) {
  const guard = await requireRole("admin");
  if (!guard.ok) {
    return guard.response;
  }
  const { id } = await params;
  try {
    await deleteFile(encodeURIComponent(id));
    return NextResponse.json({ id, type: "file_deleted" });
  } catch (e) {
    if (e instanceof EngineError && e.status === 404) {
      return NextResponse.json({ error: "Video not found." }, { status: 404 });
    }
    return NextResponse.json(
      { error: "The engine could not remove this video." },
      { status: 502 }
    );
  }
}
