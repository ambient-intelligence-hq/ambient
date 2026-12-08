import { NextResponse } from "next/server";
import { listFiles, uploadFileStream } from "@/lib/ambient/engine";
import { engineScopeFor, requireRole } from "@/lib/auth-guard";

// This path is excluded from the proxy (see POST below), so both handlers have to
// check sign-in themselves, including a guest cookie left from before closing.

// GET /api/ambient/files — list videos in the engine.
export async function GET() {
  const guard = await requireRole("member");
  if (!guard.ok) {
    return guard.response;
  }
  try {
    const data = await listFiles(engineScopeFor(guard.user));
    return NextResponse.json(data);
  } catch (e) {
    return NextResponse.json({ error: (e as Error).message }, { status: 502 });
  }
}

// POST /api/ambient/files — upload a video (multipart) to the engine.
// Excluded from the proxy (see proxy.ts): the proxy would buffer the body in
// memory and cut it off at 10MB. So sign-in is checked here, and the body is
// streamed through to the engine untouched. Admins only: an upload adds to the
// shared library and starts indexing.
export async function POST(request: Request) {
  const guard = await requireRole("admin");
  if (!guard.ok) {
    return guard.response;
  }
  const contentType = request.headers.get("content-type") ?? "";
  if (!contentType.startsWith("multipart/form-data") || !request.body) {
    return NextResponse.json(
      { error: "multipart file upload required" },
      { status: 400 }
    );
  }
  try {
    const meta = await uploadFileStream(
      request.body,
      contentType,
      request.signal
    );
    return NextResponse.json(meta);
  } catch (e) {
    return NextResponse.json({ error: (e as Error).message }, { status: 502 });
  }
}
