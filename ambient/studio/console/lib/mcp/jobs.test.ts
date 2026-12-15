import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import {
  checkFiles,
  JOB_TOOLS,
  type JobEngine,
  jobToolNamed,
  manifestName,
} from "./jobs";
import { handleMessage } from "./protocol";

const rpc = (method: string, params?: unknown) => ({
  id: 1,
  jsonrpc: "2.0",
  method,
  params,
});
const handlers = (admin: boolean, calls: string[] = []) => ({
  admin,
  callTool: (name: string) => {
    calls.push(name);
    return Promise.resolve({
      content: [{ text: "ok", type: "text" as const }],
    });
  },
});

afterEach(() => {
  delete process.env.MCP_JOB_MAX_BUDGET_USD;
});

// A fake engine that records what it was asked and answers from `answers`.
function fakeJobs(answers: Record<string, unknown> = {}) {
  const seen: { body?: unknown; method: string; path: string }[] = [];
  const answer = (method: string, path: string, body?: unknown) => {
    seen.push({ body, method, path });
    const key = `${method} ${path.split("?")[0]}`;
    const a = answers[key];
    if (a instanceof Error) {
      throw a;
    }
    return a ?? {};
  };
  const jobs: JobEngine = {
    get: async (path) => answer("GET", path),
    post: async (path, body) => answer("POST", path, body),
  };
  return { jobs, seen };
}

const run = (over: Record<string, unknown> = {}) => ({
  budget_usd: 1,
  cost_per_item: null,
  done: 0,
  failed: 0,
  failed_by_kind: {},
  id: "run_abc123def456",
  kind: "trial",
  pending: 2,
  recipe_name: "ego-coach",
  recipe_version: 3,
  running: 0,
  spent: 0,
  status: "running",
  total: 2,
  ...over,
});

const textOf = (out: { content: { type: string }[] }): string => {
  const first = out.content[0] as { text?: string };
  return first.text ?? "";
};
function named(name: string) {
  const t = jobToolNamed(name);
  if (!t) {
    throw new Error(`no job tool ${name}`);
  }
  return t;
}
const last = <T>(xs: T[]): T => xs.at(-1) as T;

const MANIFEST = {
  "manifest.yaml": "format: ambient.manifest/v1\nname: ego-coach\n",
};

test("job tools are listed, described and callable for admins only", async () => {
  const names = JOB_TOOLS.map((t) => t.name);
  const member: any = await handleMessage(rpc("tools/list"), handlers(false));
  assert.ok(!member.result.tools.some((t: any) => names.includes(t.name)));
  const admin: any = await handleMessage(rpc("tools/list"), handlers(true));
  const listed = admin.result.tools.filter((t: any) => names.includes(t.name));
  assert.deepEqual(
    listed.map((t: any) => t.name),
    names
  );
  for (const t of listed) {
    assert.equal(t.annotations.readOnlyHint, false, t.name);
    assert.equal(t.inputSchema.type, "object", t.name);
  }
  const calls: string[] = [];
  const refused: any = await handleMessage(
    rpc("tools/call", { arguments: {}, name: "run_manifest" }),
    handlers(false, calls)
  );
  assert.equal(refused.error.code, -32_602);
  assert.deepEqual(calls, []);
  await handleMessage(
    rpc("tools/call", { arguments: {}, name: "run_manifest" }),
    handlers(true, calls)
  );
  assert.deepEqual(calls, ["run_manifest"]);
  // The job guide is in an admin's instructions only.
  const i1: any = await handleMessage(rpc("initialize", {}), handlers(false));
  const i2: any = await handleMessage(rpc("initialize", {}), handlers(true));
  assert.ok(!i1.result.instructions.includes("save_manifest"));
  assert.ok(i2.result.instructions.includes("save_manifest"));
});

test("a manifest's name and files are checked before sending", () => {
  assert.equal(
    manifestName("format: x\nname: ego-coach # the coach\n"),
    "ego-coach"
  );
  assert.equal(manifestName("name: 'Ego Coach'\n"), null);
  assert.ok("problem" in checkFiles(["a"]));
  assert.ok("problem" in checkFiles({ "prompts/a.md": "x" }));
  assert.ok("problem" in checkFiles({ "manifest.yaml": 3 }));
  assert.deepEqual(checkFiles(MANIFEST), { files: MANIFEST });
});

test("save_manifest sends the files and shows problems with where they are", async () => {
  const save = named("save_manifest");
  const ok = fakeJobs({
    "POST /jobs/recipes": {
      spec: {
        steps: [
          { id: "see", uses: "model" },
          { id: "coach", publish: "coach", uses: "code" },
        ],
      },
      version: 3,
    },
  });
  const out = await save.run({ files: MANIFEST }, ok.jobs);
  assert.ok(!out.isError);
  assert.match(
    textOf(out),
    /ego-coach@3.*see \(model\), coach \(code, publishes coach\)/s
  );
  assert.deepEqual(ok.seen[0].body, {
    name: "ego-coach",
    spec: { executor: "manifest", manifest: MANIFEST },
  });
  // The call log keeps file names, not the files.
  assert.deepEqual(save.logArgs?.({ files: MANIFEST }), {
    files: ["manifest.yaml"],
  });

  const err = Object.assign(new Error("400"), {
    details: {
      problems: [
        {
          problem: "'chek' is neither source nor a step",
          where: "steps.status.rows",
        },
      ],
    },
    engineMessage: "the manifest has 1 problem(s)",
    status: 400,
  });
  const bad = await save.run(
    { files: MANIFEST },
    fakeJobs({ "POST /jobs/recipes": err }).jobs
  );
  assert.ok(bad.isError);
  assert.match(textOf(bad), /steps\.status\.rows: 'chek' is neither/);
});

test("run_manifest needs a budget under the cap and one kind of target", async () => {
  const tool = named("run_manifest");
  const { jobs, seen } = fakeJobs({ "POST /jobs/runs": run() });
  assert.ok(
    (await tool.run({ recipe: "ego-coach", videos: ["v1"] }, jobs)).isError
  );
  assert.ok(
    (
      await tool.run(
        { budget_usd: 6, recipe: "ego-coach", videos: ["v1"] },
        jobs
      )
    ).isError
  );
  process.env.MCP_JOB_MAX_BUDGET_USD = "10";
  assert.ok(
    !(
      await tool.run(
        { budget_usd: 6, recipe: "ego-coach", videos: ["v1"] },
        jobs
      )
    ).isError
  );
  assert.ok(
    (
      await tool.run(
        { budget_usd: 1, collection: "c", recipe: "ego-coach", videos: ["v1"] },
        jobs
      )
    ).isError
  );
  assert.ok(
    (await tool.run({ budget_usd: 1, recipe: "ego-coach" }, jobs)).isError
  );
  const out = await tool.run(
    {
      budget_usd: 1,
      collection: "test-1",
      count: 5,
      recipe: "ego-coach",
      version: 3,
    },
    jobs
  );
  assert.match(textOf(out), /trial: nothing is published/);
  assert.deepEqual(last(seen).body, {
    budget_usd: 1,
    collection_id: "test-1",
    count: 5,
    kind: "trial",
    recipe: "ego-coach",
    version: 3,
  });
  await tool.run(
    { budget_usd: 1, kind: "full", recipe: "ego-coach", videos: ["v1", "v2"] },
    jobs
  );
  assert.deepEqual(last(seen).body, {
    budget_usd: 1,
    items: ["v1", "v2"],
    kind: "full",
    recipe: "ego-coach",
  });
});

test("job_status shows the run and each step; read_job_rows pages rows", async () => {
  const { jobs, seen } = fakeJobs({
    "GET /jobs/runs/run_abc123def456": run({
      cost_per_item: 0.004,
      done: 2,
      seconds_per_item: 30,
      spent: 0.008,
      status: "done",
    }),
    "GET /jobs/runs/run_abc123def456/rows": {
      data: [
        {
          moment_id: "v1@12-12",
          output: { line: "hands" },
          row_id: "r1",
          state: "ok",
        },
        {
          error: "502",
          error_kind: "server",
          moment_id: "v2@3-3",
          row_id: "r2",
          state: "failed",
        },
      ],
      has_more: true,
      next_offset: 2,
    },
    "GET /jobs/runs/run_abc123def456/steps": {
      data: [
        {
          cost_usd: 0.008,
          dropped: 0,
          failed: 1,
          id: "see",
          ok: 5,
          uses: "model",
        },
      ],
    },
  });
  const status = await named("job_status").run(
    { run_id: "run_abc123def456" },
    jobs
  );
  assert.match(
    textOf(status),
    /2\/2 done.*per video \$0\.0040.*see \(model\): 5 ok, 0 dropped, 1 failed/s
  );
  assert.ok(
    (await named("job_status").run({ run_id: "../admin" }, jobs)).isError
  );
  const rows = await named("read_job_rows").run(
    { limit: 2, run_id: "run_abc123def456", state: "failed", step: "see" },
    jobs
  );
  const text = textOf(rows);
  assert.match(text, /"row_id": "r1"/);
  assert.match(text, /"error": "502"/);
  assert.match(text, /offset=2/);
  assert.equal(
    last(seen).path,
    "/jobs/runs/run_abc123def456/rows?step=see&state=failed&limit=2&offset=0"
  );
});

test("retry and control go to the right routes, with the budget cap", async () => {
  const { jobs, seen } = fakeJobs({
    "POST /jobs/runs/run_abc123def456/pause": run({ status: "paused" }),
    "POST /jobs/runs/run_abc123def456/resume": run(),
    "POST /jobs/runs/run_abc123def456/retry": run({ id: "run_fff000aaa111" }),
  });
  const retry = await named("retry_job").run(
    { budget_usd: 0.5, run_id: "run_abc123def456" },
    jobs
  );
  assert.match(textOf(retry), /run_fff000aaa111/);
  assert.deepEqual(last(seen).body, { budget_usd: 0.5 });
  assert.ok(
    (
      await named("retry_job").run(
        { budget_usd: 50, run_id: "run_abc123def456" },
        jobs
      )
    ).isError
  );
  await named("control_job").run(
    { action: "pause", run_id: "run_abc123def456" },
    jobs
  );
  await named("control_job").run(
    { action: "resume", budget_usd: 2, run_id: "run_abc123def456" },
    jobs
  );
  assert.deepEqual(seen.map((s) => s.path).slice(-2), [
    "/jobs/runs/run_abc123def456/pause",
    "/jobs/runs/run_abc123def456/resume",
  ]);
  assert.deepEqual(last(seen).body, { budget_usd: 2 });
  assert.ok(
    (
      await named("control_job").run(
        { action: "delete", run_id: "run_abc123def456" },
        jobs
      )
    ).isError
  );
});
