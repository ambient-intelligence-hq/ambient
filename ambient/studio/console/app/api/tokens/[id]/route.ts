import { NextResponse } from "next/server";
import { requireRole } from "@/lib/auth-guard";
import { revokeAccessToken } from "@/lib/db/queries";

// DELETE /api/tokens/<id>: revoke a token. Your own; an admin may revoke any.
export async function DELETE(
  _request: Request,
  { params }: { params: Promise<{ id: string }> }
) {
  const guard = await requireRole("member");
  if (!guard.ok) {
    return guard.response;
  }
  const { id } = await params;
  if (!/^[0-9a-f-]{36}$/i.test(id)) {
    return NextResponse.json({ error: "not found" }, { status: 404 });
  }
  const revoked = await revokeAccessToken(
    id,
    guard.user.role === "admin" ? undefined : guard.user.id
  );
  return revoked
    ? new Response(null, { status: 204 })
    : NextResponse.json({ error: "not found" }, { status: 404 });
}
