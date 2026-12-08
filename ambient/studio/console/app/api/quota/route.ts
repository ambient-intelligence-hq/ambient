import { NextResponse } from "next/server";
import { requireViewer } from "@/lib/auth-guard";
import { type Bucket, clientIp, isLimited, quotaSubject } from "@/lib/quota";
import { quotaStates } from "@/lib/quota-server";

// GET /api/quota: what the caller has left in each limited bucket. Admins and
// installs with no limits get an empty list.
export async function GET(request: Request) {
  const viewer = await requireViewer();
  if (!viewer.ok) {
    return viewer.response;
  }
  if (!isLimited(viewer.user?.role)) {
    return NextResponse.json({ data: [] });
  }
  // A visitor can only search; asking needs an account.
  const buckets: Bucket[] = viewer.user
    ? ["fast", "deep", "collection", "search"]
    : ["search"];
  const subject = quotaSubject(viewer.user?.id, clientIp(request.headers));
  return NextResponse.json({ data: await quotaStates(subject, buckets) });
}
