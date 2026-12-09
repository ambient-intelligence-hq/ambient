import { NextResponse } from "next/server";
import { requireRole } from "@/lib/auth-guard";
import { parseDatasetRequest, REQUESTS_PER_DAY } from "@/lib/dataset-request";
import {
  countDatasetRequestsSince,
  createDatasetRequest,
  listDatasetRequests,
} from "@/lib/db/queries";

const DAY_MS = 24 * 60 * 60 * 1000;

// POST /api/dataset-requests: a signed-in person asks for a dataset to be
// added (name, link, why). A few a day each; admins are not limited.
export async function POST(request: Request) {
  const guard = await requireRole("member");
  if (!guard.ok) {
    return guard.response;
  }
  const parsed = parseDatasetRequest(await request.json().catch(() => null));
  if (!parsed.ok) {
    return NextResponse.json({ error: parsed.error }, { status: 400 });
  }
  if (guard.user.role !== "admin") {
    const recent = await countDatasetRequestsSince(
      guard.user.id,
      new Date(Date.now() - DAY_MS)
    );
    if (recent >= REQUESTS_PER_DAY) {
      return NextResponse.json(
        {
          error: `You can send ${REQUESTS_PER_DAY} requests a day. Try again tomorrow.`,
        },
        { status: 429 }
      );
    }
  }
  const row = await createDatasetRequest({
    ...parsed.value,
    userId: guard.user.id,
  });
  return NextResponse.json({ id: row.id }, { status: 201 });
}

// GET /api/dataset-requests: what people have asked for, newest first (admins).
export async function GET() {
  const guard = await requireRole("admin");
  if (!guard.ok) {
    return guard.response;
  }
  return NextResponse.json({ data: await listDatasetRequests() });
}
