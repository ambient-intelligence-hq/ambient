import { NextResponse } from "next/server";
import {
  getEngineStatus,
  pauseEngine,
  resumeEngine,
} from "@/lib/ambient/engine";
import { requireRole } from "@/lib/auth-guard";
import { type EngineStatus, runRefusal } from "@/lib/engine-status";

// What a signed-in user is told: whether questions may start, and why not.
// Admins also get the engine's own report (today's spend, the cap, the pause).
function view(status: EngineStatus | null, admin: boolean) {
  return {
    refusal: runRefusal(status),
    ...(admin ? { engine: status } : {}),
  };
}

// GET /api/status. If the engine can't be reached this reports no refusal:
// the chat route and the engine decide for real when a question is sent.
export async function GET() {
  const guard = await requireRole();
  if (!guard.ok) {
    return guard.response;
  }
  const status = await getEngineStatus().catch(() => null);
  return NextResponse.json(view(status, guard.user.role === "admin"));
}

// POST /api/status {action: "pause" | "resume", reason?}: admins only.
// A pause refuses new questions and imports for everyone until resumed.
export async function POST(request: Request) {
  const guard = await requireRole("admin");
  if (!guard.ok) {
    return guard.response;
  }
  const body = await request.json().catch(() => null);
  const action = body?.action;
  if (action !== "pause" && action !== "resume") {
    return NextResponse.json(
      { error: "action must be 'pause' or 'resume'" },
      { status: 400 }
    );
  }
  try {
    const status =
      action === "pause"
        ? await pauseEngine(
            typeof body.reason === "string" ? body.reason : undefined
          )
        : await resumeEngine();
    return NextResponse.json(view(status, true));
  } catch {
    return NextResponse.json(
      { error: "The engine could not be reached." },
      { status: 502 }
    );
  }
}
