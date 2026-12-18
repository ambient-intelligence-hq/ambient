import { NextResponse } from "next/server";
import { requireRole } from "@/lib/auth-guard";
import { listAllResultPages, listResultPages } from "@/lib/db/queries";

// GET /api/results: the results pages your agents saved. ?all=1 lists
// everyone's, for admins.
export async function GET(request: Request) {
  const all = new URL(request.url).searchParams.get("all") === "1";
  const guard = await requireRole(all ? "admin" : "member");
  if (!guard.ok) {
    return guard.response;
  }
  return NextResponse.json({
    data: all
      ? await listAllResultPages()
      : await listResultPages(guard.user.id),
  });
}
