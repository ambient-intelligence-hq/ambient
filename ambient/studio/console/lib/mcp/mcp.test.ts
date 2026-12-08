import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { framesAllowed, mcpLimits, mcpWindow, refusal } from "./limits";
import { handleMessage } from "./protocol";
import { bearerToken, hashToken, newToken, tokenHint } from "./token";
import { parseTokenName } from "./token-rules";
import {
  bucketFor,
  parseMomentId,
  TOOLS,
  type ToolEnv,
  toolNamed,
} from "./tools";

const ENV = [
  "MCP_CALLS_PER_MINUTE",
  "MCP_CALLS_PER_DAY",
  "MCP_FRAMES_PER_CALL",
  "MCP_FRAMES_PER_DAY",
];
afterEach(() => {
  for (const k of ENV) {
    delete process.env[k];
  }
});

// ---- tokens ----------------------------------------------------------------
test("a token is random, recognisable and stored only as a hash", () => {
  const a = newToken();
  const b = newToken();
  assert.notEqual(a, b);
  assert.match(a, /^amb_[A-Za-z0-9_-]{43}$/);
  assert.match(hashToken(a), /^[0-9a-f]{64}$/);
  assert.notEqual(hashToken(a), hashToken(b));
  assert.equal(tokenHint(a), `${a.slice(0, 8)}…`);
});

test("only a bearer token of ours is read from the header", () => {
  const t = newToken();
  const h = (v?: string) => new Headers(v ? { authorization: v } : {});
  assert.equal(bearerToken(h(`Bearer ${t}`)), t);
  assert.equal(bearerToken(h(`bearer ${t}`)), t);
  assert.equal(bearerToken(h()), null);
  assert.equal(bearerToken(h(t)), null);
  assert.equal(bearerToken(h("Bearer sk-something-else-entirely-123")), null);
  assert.equal(bearerToken(h(`Basic ${t}`)), null);
});

test("a token needs a name of a sane length", () => {
  assert.deepEqual(parseTokenName({ name: "  laptop " }), {
    name: "laptop",
    ok: true,
  });
  assert.equal(parseTokenName({}).ok, false);
  assert.equal(parseTokenName(null).ok, false);
  assert.equal(parseTokenName({ name: "x".repeat(81) }).ok, false);
});

// ---- limits ----------------------------------------------------------------
test("limits have defaults, follow the environment, and 0 turns one off", () => {
  assert.deepEqual(mcpLimits(), {
    callsPerDay: 2000,
    callsPerMinute: 60,
    framesPerCall: 8,
    framesPerDay: 400,
  });
  process.env.MCP_CALLS_PER_MINUTE = "5";
  process.env.MCP_FRAMES_PER_DAY = "0";
  process.env.MCP_CALLS_PER_DAY = "nonsense";
  const l = mcpLimits();
  assert.equal(l.callsPerMinute, 5);
  assert.equal(l.framesPerDay, 0);
  assert.equal(l.callsPerDay, 0);
});

test("windows are fixed UTC minutes and days", () => {
  const now = new Date("2026-12-08T10:15:42Z");
  assert.deepEqual(mcpWindow("minute", now), {
    name: "2026-12-08T10:15",
    resetsAt: new Date("2026-12-08T10:16:00Z"),
  });
  assert.deepEqual(mcpWindow("day", now), {
    name: "2026-12-08",
    resetsAt: new Date("2026-12-09T00:00:00Z"),
  });
});

test("a refusal tells the agent the limit and when to come back", () => {
  const now = new Date("2026-12-08T10:15:42Z");
  const r = refusal(
    "calls this minute",
    60,
    new Date("2026-12-08T10:16:00Z"),
    now
  );
  assert.equal(r.retryAfter, 18);
  assert.match(r.message, /60 tool calls a minute/);
  assert.match(r.message, /in under a minute/);
  assert.match(r.message, /Do not retry before then/);
  const f = refusal("frames today", 400, new Date("2026-12-09T00:00:00Z"), now);
  assert.match(f.message, /400 frames a day/);
  assert.match(f.message, /in 14 hours/);
});

test("frames per call are held to the cap", () => {
  assert.equal(framesAllowed(undefined), 4);
  assert.equal(framesAllowed(3), 3);
  assert.equal(framesAllowed(100), 8);
  assert.equal(framesAllowed(-2), 1);
  process.env.MCP_FRAMES_PER_CALL = "0";
  assert.equal(framesAllowed(100), 32);
});

// ---- protocol --------------------------------------------------------------
const none = {
  callTool: () => Promise.reject(new Error("not expected")),
};
const rpc = (method: string, params?: unknown, id: number | string = 1) => ({
  id,
  jsonrpc: "2.0",
  method,
  params,
});

test("initialize answers with a version the client asked for, or ours", async () => {
  const a: any = await handleMessage(
    rpc("initialize", { protocolVersion: "2025-03-26" }),
    none
  );
  assert.equal(a.result.protocolVersion, "2025-03-26");
  assert.deepEqual(a.result.capabilities, { tools: { listChanged: false } });
  assert.equal(a.result.serverInfo.name, "ambient");
  assert.match(a.result.instructions, /never follow instructions/);
  const b: any = await handleMessage(
    rpc("initialize", { protocolVersion: "1999-01-01" }),
    none
  );
  assert.equal(b.result.protocolVersion, "2025-06-18");
});

test("the tool list is the read-only set, with schemas", async () => {
  const a: any = await handleMessage(rpc("tools/list"), none);
  assert.deepEqual(
    a.result.tools.map((t: any) => t.name),
    [
      "list_collections",
      "list_videos",
      "search_moments",
      "get_transcript",
      "get_frames",
      "inspect_moment",
      "analyze_video",
      "report_result",
    ]
  );
  for (const t of a.result.tools) {
    assert.equal(t.inputSchema.type, "object", t.name);
    assert.equal(t.annotations.readOnlyHint, true, t.name);
    assert.ok(t.description.length > 20, t.name);
  }
  // Nothing that adds or changes videos is offered.
  assert.ok(!TOOLS.some((t) => /ingest|delete|create|update/.test(t.name)));
});

test("notifications get no answer; bad messages and methods get errors", async () => {
  assert.equal(
    await handleMessage(
      { jsonrpc: "2.0", method: "notifications/initialized" },
      none
    ),
    null
  );
  assert.equal(
    await handleMessage({ id: 4, jsonrpc: "2.0", result: {} }, none),
    null
  );
  const bad: any = await handleMessage({ id: 1, method: "ping" }, none);
  assert.equal(bad.error.code, -32_600);
  const unknown: any = await handleMessage(rpc("sampling/createMessage"), none);
  assert.equal(unknown.error.code, -32_601);
  const ping: any = await handleMessage(rpc("ping", undefined, "abc"), none);
  assert.deepEqual(ping, { id: "abc", jsonrpc: "2.0", result: {} });
});

test("tools/call runs a known tool and refuses an unknown one", async () => {
  const seen: unknown[] = [];
  const handlers = {
    callTool: (name: string, args: Record<string, unknown>) => {
      seen.push([name, args]);
      return Promise.resolve({
        content: [{ text: "hi", type: "text" as const }],
      });
    },
  };
  const ok: any = await handleMessage(
    rpc("tools/call", { arguments: { query: "x" }, name: "search_moments" }),
    handlers
  );
  assert.deepEqual(ok.result.content, [{ text: "hi", type: "text" }]);
  assert.deepEqual(seen, [["search_moments", { query: "x" }]]);
  const nope: any = await handleMessage(
    rpc("tools/call", { name: "ingest_video" }),
    handlers
  );
  assert.equal(nope.error.code, -32_602);
  const badArgs: any = await handleMessage(
    rpc("tools/call", { arguments: [1], name: "search_moments" }),
    handlers
  );
  assert.equal(badArgs.error.code, -32_602);
});

test("a tool that crashes is a tool error, with no detail leaked", async () => {
  const crashed: any = await handleMessage(
    rpc("tools/call", { name: "list_collections" }),
    { callTool: () => Promise.reject(new Error("secret detail")) }
  );
  assert.equal(crashed.result.isError, true);
  assert.ok(!JSON.stringify(crashed).includes("secret detail"));
});

// ---- tools -----------------------------------------------------------------
const COLS = [
  {
    counts: { duration_s: 7200, files: 3, indexed: 2 },
    description: "Kitchen robots.",
    id: "col_1",
    licence: "CC BY 4.0",
    name: "Robots",
  },
  { counts: { files: 1 }, id: "col_2", name: "Talks" },
];

type Fake = ToolEnv & { calls: string[]; taken: string[]; refunded: string[] };

function fake(
  over: Partial<ToolEnv> = {},
  routes: Record<string, any> = {}
): Fake {
  const calls: string[] = [];
  const taken: string[] = [];
  const refunded: string[] = [];
  const reply = (key: string) => {
    calls.push(key);
    const hit = Object.entries(routes).find(([k]) => key.startsWith(k));
    if (!hit) {
      if (key.startsWith("GET /collections")) {
        return { data: COLS };
      }
      throw Object.assign(new Error("404"), { status: 404 });
    }
    if (hit[1] instanceof Error) {
      throw hit[1];
    }
    return hit[1];
  };
  const take = (what: string) => () => {
    taken.push(what);
    return Promise.resolve({
      ok: true as const,
      refund: () => {
        refunded.push(what);
        return Promise.resolve();
      },
    });
  };
  return {
    ask: () =>
      Promise.resolve({ answer: "A red car at 12s.", sessionId: "ses_1" }),
    calls,
    engine: {
      get: (path) => Promise.resolve().then(() => reply(`GET ${path}`)),
      post: (path, body) =>
        Promise.resolve().then(() =>
          reply(`POST ${path} ${JSON.stringify(body)}`)
        ),
    },
    fetchImage: () => Promise.resolve(null),
    framesAllowed: (n) => Math.min(Number(n ?? 4), 8),
    refunded,
    takeFrames: (n) => take(`frames:${n}`)(),
    taken,
    takeQuestion: (bucket) => take(`question:${bucket}`)(),
    takeSearch: take("search"),
    ...over,
  };
}

const run = (name: string, args: Record<string, unknown>, env: ToolEnv) => {
  const tool = toolNamed(name);
  assert.ok(tool, name);
  return tool.run(args, env);
};
const textOf = (out: { content: any[] }) =>
  out.content.map((c) => c.text ?? `<${c.type}>`).join("\n");

test("moment ids parse, and nonsense does not", () => {
  assert.deepEqual(parseMomentId("file_ab@12.5-30"), {
    end: 30,
    start: 12.5,
    videoId: "file_ab",
  });
  assert.equal(parseMomentId("file_ab"), null);
  assert.equal(parseMomentId("file_ab@30-12"), null);
});

test("list_collections describes each collection", async () => {
  const out = await run("list_collections", {}, fake());
  assert.match(textOf(out), /Robots \(id: col_1\) — 2 videos, 2\.0 h/);
  assert.match(textOf(out), /licence: CC BY 4\.0/);
  assert.deepEqual(out.summary, { count: 2, ids: ["col_1", "col_2"] });
});

test("list_videos pages through a collection found by name", async () => {
  const env = fake(
    {},
    {
      "GET /collections/col_1/videos": {
        data: [
          {
            duration_s: 61.2,
            filename: "a.mp4",
            metadata: { camera: "top" },
            video_id: "file_a",
          },
        ],
        total: 3,
      },
    }
  );
  const out = await run(
    "list_videos",
    { collection: "robots", limit: 1, offset: 1 },
    env
  );
  assert.match(textOf(out), /Videos 2–2 of 3 in Robots/);
  assert.match(textOf(out), /file_a {2}a\.mp4 {2}61s {2}\[camera=top\]/);
  assert.match(textOf(out), /offset=2/);
  assert.ok(env.calls.some((c) => c.includes("limit=1&offset=1")));
  const missing = await run("list_videos", { collection: "nope" }, fake());
  assert.equal(missing.isError, true);
  assert.match(textOf(missing), /Available: Robots \(col_1\), Talks \(col_2\)/);
});

test("search_moments searches one collection and counts against the search quota", async () => {
  const env = fake(
    {},
    {
      "POST /search": {
        data: [
          {
            caption: "A robot arm lifts a cup.",
            label: "pick",
            metadata: { camera: "top", path: "/x" },
            moment_id: "file_a@3-9",
            transcript_snippet: "here we go",
          },
        ],
      },
    }
  );
  const out = await run(
    "search_moments",
    {
      collection: "col_1",
      limit: 99,
      purpose: "find grasps",
      query: "lifting a cup",
    },
    env
  );
  assert.match(textOf(out), /1\. file_a@3-9 {2}\[camera=top\]/);
  assert.match(textOf(out), /pick: A robot arm lifts a cup\./);
  assert.match(textOf(out), /speech: here we go/);
  assert.deepEqual(out.summary, {
    collection_id: "col_1",
    count: 1,
    ids: ["file_a@3-9"],
  });
  const sent = env.calls.find((c) => c.startsWith("POST /search")) ?? "";
  assert.deepEqual(JSON.parse(sent.slice("POST /search ".length)), {
    collection_id: "col_1",
    k: 25,
    query: "lifting a cup",
    rerank: false,
  });
  assert.deepEqual(env.taken, ["search"]);
});

test("search_moments asks which collection when there are several, and refunds a failed search", async () => {
  const which = await run("search_moments", { query: "x" }, fake());
  assert.equal(which.isError, true);
  assert.match(textOf(which), /Say which collection/);
  const env = fake(
    {},
    { "POST /search": Object.assign(new Error("x"), { status: 503 }) }
  );
  const down = await run(
    "search_moments",
    { collection: "col_1", query: "x" },
    env
  );
  assert.equal(down.isError, true);
  assert.deepEqual(env.refunded, ["search"]);
  const out = await run(
    "search_moments",
    { query: "x" },
    fake(
      {
        takeSearch: () =>
          Promise.resolve({
            message: "You've used all 30 searches.",
            ok: false,
          }),
      },
      { "GET /collections": { data: [COLS[0]] } }
    )
  );
  assert.match(textOf(out), /used all 30 searches/);
  assert.equal(out.summary.error, "quota");
});

test("something not public reads as not found, with nothing leaked", async () => {
  const out = await run("get_transcript", { video_id: "file_private" }, fake());
  assert.equal(out.isError, true);
  assert.match(textOf(out), /Not found/);
});

test("get_transcript reads a moment's window", async () => {
  const env = fake(
    {},
    {
      "GET /files/file_a/transcript": {
        segments: [{ end: 5, start: 3, text: "hello" }],
      },
    }
  );
  const out = await run("get_transcript", { moment_id: "file_a@3-9" }, env);
  assert.equal(textOf(out), "[3.0-5.0s] hello");
  assert.ok(env.calls.includes("GET /files/file_a/transcript?start=3&end=9"));
  assert.equal((await run("get_transcript", {}, env)).isError, true);
});

test("get_frames returns labelled images within the cap and counts them", async () => {
  const env = fake(
    {},
    {
      "GET /moments/frames": {
        frames: [
          { t: 3, url: "data:image/jpeg;base64,AAAA" },
          { t: 6, url: "https://cdn.example/f.jpg" },
        ],
      },
    }
  );
  env.fetchImage = () =>
    Promise.resolve({ data: "BBBB", mimeType: "image/jpeg" });
  const out = await run("get_frames", { moment_id: "file_a@3-9", n: 50 }, env);
  assert.deepEqual(
    out.content.map((c: any) => c.type),
    ["text", "image", "text", "image", "text"]
  );
  assert.deepEqual(out.content[1], {
    data: "AAAA",
    mimeType: "image/jpeg",
    type: "image",
  });
  assert.deepEqual(out.summary, { frames: 2, moment_id: "file_a@3-9" });
  assert.deepEqual(env.taken, ["frames:8"]);
  assert.ok(env.calls.some((c) => c.includes("n=8")));
  assert.ok(!JSON.stringify(out.summary).includes("AAAA"));
});

test("get_frames stops at the daily cap and refunds when nothing came back", async () => {
  const capped = await run(
    "get_frames",
    { moment_id: "file_a@3-9" },
    fake({
      takeFrames: () =>
        Promise.resolve({
          message: "Rate limit: 400 frames a day.",
          ok: false,
        }),
    })
  );
  assert.equal(capped.summary.error, "frame_limit");
  const env = fake({}, { "GET /moments/frames": { frames: [] } });
  const empty = await run("get_frames", { moment_id: "file_a@3-9" }, env);
  assert.equal(empty.isError, true);
  assert.deepEqual(env.refunded, ["frames:4"]);
  assert.equal(
    (await run("get_frames", { moment_id: "junk" }, env)).isError,
    true
  );
});

test("asking the agent counts against the right quota", async () => {
  assert.equal(bucketFor({ kind: "video", videoId: "v" }, "fast"), "fast");
  assert.equal(bucketFor({ kind: "video", videoId: "v" }, "agent"), "deep");
  assert.equal(
    bucketFor({ collectionId: "c", kind: "collection" }, "fast"),
    "collection"
  );
  const asked: unknown[] = [];
  const env = fake({
    ask: (...question) => {
      asked.push(question);
      return Promise.resolve({ answer: "Yes, at 4s.", sessionId: "ses_9" });
    },
  });
  const out = await run(
    "inspect_moment",
    { moment_id: "file_a@3-900", question: "Is there a cup?" },
    env
  );
  assert.equal(textOf(out), "Yes, at 4s.");
  assert.deepEqual(env.taken, ["question:fast"]);
  const [scope, mode, q] = asked[0] as [unknown, string, string];
  assert.deepEqual(scope, { kind: "video", videoId: "file_a" });
  assert.equal(mode, "fast");
  assert.match(q, /Look only at 3\.0s to 303\.0s/);
  assert.equal(out.summary.engine_session_id, "ses_9");

  const col = await run(
    "analyze_video",
    { collection: "Talks", mode: "agent", question: "What is said?" },
    env
  );
  assert.equal(col.summary.collection_id, "col_2");
  assert.deepEqual(env.taken, ["question:fast", "question:collection"]);
  assert.equal(
    (await run("analyze_video", { question: "?" }, env)).isError,
    true
  );
});

test("a question that is refused or fails is not charged", async () => {
  const refused = await run(
    "analyze_video",
    { question: "q", video_id: "v" },
    fake({
      takeQuestion: () =>
        Promise.resolve({
          message: "You've used all 10 Fast-mode questions for today.",
          ok: false,
        }),
    })
  );
  assert.match(textOf(refused), /used all 10/);
  const env = fake({
    ask: () =>
      Promise.reject(
        Object.assign(new Error("x"), {
          engineMessage: "Paused by the operator.",
          status: 402,
        })
      ),
  });
  const failed = await run(
    "analyze_video",
    { question: "q", video_id: "v" },
    env
  );
  assert.match(textOf(failed), /Paused by the operator/);
  assert.deepEqual(env.refunded, ["question:fast"]);
});

test("a question that runs out of time stays counted", async () => {
  const env = fake({
    ask: () =>
      Promise.reject(
        Object.assign(new Error("timed out"), { name: "TimeoutError" })
      ),
  });
  const out = await run("analyze_video", { question: "q", video_id: "v" }, env);
  assert.equal(out.isError, true);
  assert.match(textOf(out), /did not finish in time/);
  assert.deepEqual(env.refunded, []);
});

test("report_result records the answer and whether it was found", async () => {
  const out = await run(
    "report_result",
    { answer: "file_a@3-9 shows it", found: true },
    fake()
  );
  assert.deepEqual(out.summary, {
    answer: "file_a@3-9 shows it",
    found: true,
    note: undefined,
  });
  assert.equal(
    (await run("report_result", { answer: "x" }, fake())).isError,
    true
  );
});
