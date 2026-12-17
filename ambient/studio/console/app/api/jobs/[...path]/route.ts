import { type NextRequest, NextResponse } from "next/server";
import { jobsAllowed } from "@/lib/access";
import { EngineError } from "@/lib/ambient/engine";
import { requireRole } from "@/lib/auth-guard";
import { getRun, getRunRecipe, jobsJson, listRuns } from "@/lib/jobs/server";
import { maxBudgetUsd } from "@/lib/mcp/jobs";

// /api/jobs/<engine path>: the jobs page's way to the engine's /v1/jobs routes,
// for admins only (a run calls models on the server's account). Only what the
// page reads and the four run actions are let through; anything else is a 404.
//
//   GET  /api/jobs/runs                 the recent runs, each with its progress
//   GET  /api/jobs/runs/run_1           one run
//   GET  /api/jobs/runs/run_1/steps     ... /rows, /items (query passed on)
//   GET  /api/jobs/calls/call_1         one call record
//   GET  /api/jobs/runs/run_1/recipe   the recipe version the run used
//   POST /api/jobs/runs/run_1/pause     ... /resume, /cancel, /retry

const RUN = /^runs\/(run_[A-Za-z0-9]+)$/;
const RUN_PART = /^runs\/run_[A-Za-z0-9]+\/(steps|rows|items)$/;
const CALL = /^calls\/call_[A-Za-z0-9]+$/;
// The recipe version a run used, from its owner's space.
const RUN_RECIPE = /^runs\/(run_[A-Za-z0-9]+)\/recipe$/;
const ACTION = /^runs\/(run_[A-Za-z0-9]+)\/(pause|resume|cancel|retry)$/;

// An admin who signed in as one (lib/access.ts, jobsAllowed): 401 signed
// out, 403 for members and for everyone on an open install.
async function requireJobsAdmin() {
  const guard = await requireRole("admin");
  if (guard.ok && !jobsAllowed(guard.user.role)) {
    return {
      ok: false as const,
      response: NextResponse.json(
        {
          error:
            "forbidden: jobs need an admin who signs in (STUDIO_ACCESS=github or closed)",
        },
        { status: 403 }
      ),
    };
  }
  return guard;
}

function engineError(error: unknown) {
  if (error instanceof EngineError) {
    return NextResponse.json(
      { code: error.code, error: error.engineMessage ?? error.message },
      { status: error.status }
    );
  }
  return NextResponse.json(
    { error: `engine unreachable: ${(error as Error).message}` },
    { status: 502 }
  );
}

type Params = { params: Promise<{ path: string[] }> };

export async function GET(request: NextRequest, { params }: Params) {
  const guard = await requireJobsAdmin();
  if (!guard.ok) {
    return guard.response;
  }
  const joined = (await params).path.join("/");
  const actor = guard.user.id;
  const { search } = request.nextUrl;
  try {
    if (joined === "runs") {
      const status = request.nextUrl.searchParams.get("status") ?? undefined;
      const page = await listRuns({ status }, actor);
      return NextResponse.json({ ...page, max_budget_usd: maxBudgetUsd() });
    }
    const run = RUN.exec(joined);
    if (run) {
      return NextResponse.json(await getRun(run[1], actor));
    }
    const recipe = RUN_RECIPE.exec(joined);
    if (recipe) {
      return NextResponse.json(await getRunRecipe(recipe[1], actor));
    }
    if (RUN_PART.test(joined) || CALL.test(joined)) {
      return NextResponse.json(
        await jobsJson("GET", `/${joined}${search}`, actor)
      );
    }
  } catch (error) {
    return engineError(error);
  }
  return NextResponse.json({ error: "not found" }, { status: 404 });
}

export async function POST(request: NextRequest, { params }: Params) {
  const guard = await requireJobsAdmin();
  if (!guard.ok) {
    return guard.response;
  }
  const joined = (await params).path.join("/");
  const action = ACTION.exec(joined);
  if (!action) {
    return NextResponse.json({ error: "not found" }, { status: 404 });
  }
  const [, runId, verb] = action;
  let body: Record<string, unknown> = {};
  if (verb === "resume" || verb === "retry") {
    const sent = (await request.json().catch(() => ({}))) as {
      budget_usd?: unknown;
    };
    if (sent.budget_usd !== undefined && sent.budget_usd !== null) {
      const budget = Number(sent.budget_usd);
      if (!(Number.isFinite(budget) && budget > 0)) {
        return NextResponse.json(
          { error: "budget_usd must be a positive number" },
          { status: 400 }
        );
      }
      // The same ceiling the MCP job tools keep to.
      if (budget > maxBudgetUsd()) {
        return NextResponse.json(
          { error: `budget_usd may be at most $${maxBudgetUsd()} for one run` },
          { status: 400 }
        );
      }
      body = { budget_usd: budget };
    }
  }
  try {
    return NextResponse.json(
      await jobsJson("POST", `/runs/${runId}/${verb}`, guard.user.id, body),
      { status: verb === "retry" ? 201 : 200 }
    );
  } catch (error) {
    return engineError(error);
  }
}
