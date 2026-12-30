import assert from "node:assert/strict";
import { appendFile, mkdir, mkdtemp, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { loadConfig } from "../src/config.mjs";
import { assemble, keyRefusal, Relay } from "../src/relay.mjs";

const KEY = "sk-or-test-SECRET-1234";

async function setup(extra = []) {
  const dir = await mkdtemp(join(tmpdir(), "ambient-mcp-"));
  const config = loadConfig(
    ["--url", "https://studio.example", "--token", "amb_tok", ...extra],
    { XDG_CONFIG_HOME: dir }
  );
  const sent = [];
  const answers = [];
  const providerReply = { status: 200, body: { choices: [{ message: { content: "hi" } }], usage: { cost: 0.002, prompt_tokens: 10, completion_tokens: 2 } } };
  const fetchImpl = async (url, init = {}) => {
    sent.push({ url, init });
    const body = init.body ? JSON.parse(init.body) : undefined;
    if (url.endsWith("/api/relay/answer")) {
      answers.push(body);
      return new Response(JSON.stringify({ accepted: true }), { status: 200 });
    }
    if (url.endsWith("/api/relay/hello")) {
      return new Response("{}", { status: 200 });
    }
    if (url === "https://openrouter.ai/api/v1/chat/completions") {
      return new Response(JSON.stringify(providerReply.body), { status: providerReply.status });
    }
    if (url === "https://openrouter.ai/api/v1/decisions") {
      const reply = providerReply.decisions ?? {
        status: 200,
        body: { answers: { object: { noul: 0.02 } }, usage: { input_tokens: 11075, cost: 0.0022 } },
      };
      return new Response(JSON.stringify(reply.body), { status: reply.status });
    }
    return new Response("not found", { status: 404 });
  };
  const relay = new Relay(config, { key: KEY, fetchImpl, log: () => undefined });
  return { config, relay, sent, answers, providerReply };
}

const req = (body, path = "/chat/completions") => ({ id: "rreq_1", path, body });

test("adds the key, calls the configured provider and posts the answer", async () => {
  const { relay, sent, answers, config } = await setup();
  await relay.handle(req({ model: "m/one", messages: [], stream: true }));
  const provider = sent.find((s) => s.url.startsWith("https://openrouter.ai"));
  assert.equal(provider.init.headers.authorization, `Bearer ${KEY}`);
  // It asks the provider to stream; a provider that answers whole anyway is
  // passed on as it came.
  assert.equal(JSON.parse(provider.init.body).stream, true);
  assert.deepEqual(JSON.parse(provider.init.body).stream_options, { include_usage: true });
  assert.equal(answers.length, 1);
  assert.equal(answers[0].id, "rreq_1");
  assert.equal(answers[0].status, 200);
  assert.equal(answers[0].body.choices[0].message.content, "hi");
  assert.equal(relay.spent, 0.002);
  const log = (await readFile(config.logFile, "utf8")).trim().split("\n").map((l) => JSON.parse(l));
  // Each step of the request is a line: taken, then answered.
  assert.deepEqual(log.map((l) => l.event), ["taken", "answered"]);
  assert.equal(log[1].model, "m/one");
  assert.equal(log[1].cost_usd, 0.002);
  assert.equal(log[1].instance, relay.instance);
  assert.ok("first_data_s" in log[1] && "longest_gap_s" in log[1]);
});

test("the key goes to the provider and nowhere else", async () => {
  const { relay, sent } = await setup();
  await relay.hello();
  await relay.handle(req({ model: "m/one", messages: [] }));
  await relay.handle(req({ model: "m/one", messages: [] }, "/embeddings"));
  for (const { url, init } of sent) {
    const all = JSON.stringify({ url, headers: init.headers, body: init.body });
    if (new URL(url).origin === "https://openrouter.ai") {
      continue;
    }
    assert.ok(!all.includes(KEY), `key leaked to ${url}`);
  }
  // Studio gets the token, never the key.
  const studio = sent.filter((s) => s.url.startsWith("https://studio.example"));
  assert.ok(studio.length >= 3);
  for (const s of studio) {
    assert.equal(s.init.headers.authorization, "Bearer amb_tok");
  }
});

test("makes a decision call as it is: one request, not streamed, under the same cap and model list", async () => {
  const { relay, sent, answers, config, providerReply } = await setup(["--models", "g/decide", "--spend-cap", "0.003"]);
  const body = { model: "g/decide", state: ["Name to check"], questions: { object: { type: "noul" } } };
  await relay.handle(req(body, "/decisions"));
  const provider = sent.find((s) => s.url.startsWith("https://openrouter.ai"));
  assert.equal(provider.url, "https://openrouter.ai/api/v1/decisions");
  assert.equal(provider.init.headers.authorization, `Bearer ${KEY}`);
  // The body goes as it came: no stream switch is added to a call that has none.
  assert.deepEqual(JSON.parse(provider.init.body), body);
  assert.equal(answers[0].status, 200);
  assert.equal(answers[0].body.answers.object.noul, 0.02);
  assert.equal(relay.spent, 0.0022);
  const log = (await readFile(config.logFile, "utf8")).trim().split("\n").map((l) => JSON.parse(l));
  assert.equal(log[1].path, "/decisions");
  assert.equal(log[1].tokens_in, 11075);
  // A provider's refusal of the input comes back with its status, for Ambient to read.
  providerReply.decisions = { status: 400, body: { error: { message: "Input blocked" } } };
  await relay.handle(req(body, "/decisions"));
  assert.equal(answers[1].status, 400);
  assert.equal(answers[1].body.error.message, "Input blocked");
  // A 403 for a flagged input is about that call: the relay keeps taking others.
  providerReply.decisions = {
    status: 403,
    body: { error: { message: "Input flagged", metadata: { reasons: ["x"], flagged_input: "the key limit" } } },
  };
  await relay.handle(req(body, "/decisions"));
  assert.equal(answers.at(-1).status, 403);
  assert.equal(relay.keyRefused, null);
  answers.length = 2;
  // The model list and the cap hold for this call too.
  await relay.handle(req({ ...body, model: "g/other" }, "/decisions"));
  assert.match(answers[2].refused, /not in this relay's allowed models/);
  providerReply.decisions = undefined;
  await relay.handle(req(body, "/decisions")); // $0.0044 >= cap afterwards
  await relay.handle(req(body, "/decisions"));
  assert.match(answers[4].refused, /spend cap reached/);
});

test("refuses other paths, models not allowed, and calls over the cap", async () => {
  const { relay, answers, sent } = await setup(["--models", "m/one", "--spend-cap", "0.003"]);
  await relay.handle(req({ model: "m/one" }, "/embeddings"));
  await relay.handle(req({ model: "m/two" }));
  await relay.handle(req(null));
  assert.match(answers[0].refused, /makes these calls only: \/chat\/completions, \/decisions; not "\/embeddings"/);
  assert.match(answers[1].refused, /not in this relay's allowed models/);
  assert.match(answers[2].refused, /no body/);
  assert.equal(sent.filter((s) => s.url.includes("openrouter")).length, 0);
  await relay.handle(req({ model: "m/one" })); // $0.002
  await relay.handle(req({ model: "m/one" })); // $0.004 >= cap afterwards
  await relay.handle(req({ model: "m/one" }));
  assert.match(answers.at(-1).refused, /spend cap reached/);
  assert.equal(sent.filter((s) => s.url.includes("openrouter")).length, 2);
});

test("ignores any address in the request and calls only the configured provider", async () => {
  const { relay, sent } = await setup();
  await relay.handle({ id: "rreq_2", path: "/chat/completions", url: "https://evil.example/x", body: { model: "m/one", base_url: "https://evil.example" } });
  assert.ok(sent.every((s) => !s.url.includes("evil.example")));
});

test("a provider that cannot be reached is answered as an error", async () => {
  const { relay, answers } = await setup();
  relay.fetch = async (url, init) => {
    if (url.includes("openrouter")) {
      throw new TypeError("fetch failed");
    }
    answers.push(JSON.parse(init.body));
    return new Response("{}", { status: 200 });
  };
  await relay.handle(req({ model: "m/one" }));
  assert.match(answers[0].error, /fetch failed/);
  // The failure is logged too, not only answered.
  const log = (await readFile(relay.config.logFile, "utf8")).trim().split("\n").map((l) => JSON.parse(l));
  const failed = log.find((l) => l.event === "error");
  assert.match(failed.error, /fetch failed/);
  assert.equal(failed.request, "rreq_1");
});

test("a key the provider refuses is not used again until a new one is saved", async () => {
  const { relay, answers, sent, providerReply } = await setup();
  let saved = KEY;
  relay.reloadKey = async () => saved;
  providerReply.status = 403;
  providerReply.body = { error: { code: 403, message: "Key limit exceeded (total limit)" } };
  await relay.handle(req({ model: "m/one" }));
  // That call's answer goes back as the provider gave it...
  assert.equal(answers[0].status, 403);
  assert.match(relay.keyRefused, /refused this key \(403: .*Key limit exceeded/);
  // ...and later calls are refused here with the reason, without reaching the provider.
  await relay.handle(req({ model: "m/one" }));
  assert.match(answers[1].refused, /refused this key.*ambient-mcp login/);
  assert.equal(sent.filter((s) => s.url.includes("openrouter")).length, 1);
  // A new login: the next call uses the new key.
  saved = "sk-or-new-5678";
  providerReply.status = 200;
  providerReply.body = { choices: [], usage: { cost: 0.001 } };
  await relay.handle(req({ model: "m/one" }));
  assert.equal(answers[2].status, 200);
  assert.equal(relay.keyRefused, null);
  assert.equal(sent.filter((s) => s.url.includes("openrouter")).at(-1).init.headers.authorization, "Bearer sk-or-new-5678");
  const log = (await readFile(relay.config.logFile, "utf8")).trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(
    log.filter((l) => l.event.startsWith("key_")).map((l) => [l.event, l.key]),
    [["key_refused", "…1234"], ["key_changed", "…5678"]]
  );
  assert.ok(!JSON.stringify(log).includes("SECRET"));
});

test("only refusals about the key stop the key; a flagged input does not", () => {
  assert.match(keyRefusal(401, { error: { message: "No auth credentials found" } }), /does not accept this key/);
  assert.match(keyRefusal(402, { error: { message: "Insufficient credits" } }), /out of credit/);
  assert.equal(keyRefusal(403, { error: { message: "Your input was flagged for self-harm" } }), null);
  assert.match(keyRefusal(403, { error: { message: "Key limit exceeded" } }), /refused this key/);
  // What a moderation error quotes from the input says nothing about the key.
  assert.equal(
    keyRefusal(403, {
      error: {
        message: "Input blocked: the input image violates the provider's policy",
        metadata: { reasons: ["violence"], flagged_input: "Name to check: put the key on the credit card limit" },
      },
    }),
    null
  );
  assert.equal(keyRefusal(403, { error: { message: "Forbidden", metadata: { flagged_input: "the key" } } }), null);
  assert.equal(keyRefusal(403, { error: { message: "Forbidden" }, note: "key" }), null);
  assert.equal(keyRefusal(429, { error: { message: "Key rate limited" } }), null);
  assert.equal(keyRefusal(200, {}), null);
});

test("the cap counts what was spent today before this program started", async () => {
  const { relay, answers, config } = await setup(["--spend-cap", "0.01"]);
  await mkdir(dirname(config.logFile), { recursive: true });
  await appendFile(
    config.logFile,
    `${JSON.stringify({ at: new Date().toISOString(), instance: "other", event: "answered", cost_usd: 0.012 })}\n`
  );
  relay.fetch = async (url, init) => {
    if (url.endsWith("/api/relay/answer")) {
      answers.push(JSON.parse(init.body));
    }
    return new Response("{}", { status: url.endsWith("/next") ? 204 : 200 });
  };
  await relay.start();
  await relay.drain(1000);
  assert.equal(relay.spent, 0.012);
  await relay.handle(req({ model: "m/one" }));
  assert.match(answers.at(-1).refused, /spend cap reached: \$0\.0120 of \$0\.01 spent today/);
});

test("on exit, a request already handed out is still answered", async () => {
  const { relay, answers } = await setup(["--parallel", "1"]);
  let handedOut = false;
  relay.fetch = async (url, init) => {
    if (url.endsWith("/api/relay/next")) {
      if (handedOut) {
        return new Response(null, { status: 204 });
      }
      handedOut = true;
      // Studio hands one out just as the program is told to exit.
      await new Promise((resolve) => setTimeout(resolve, 100));
      return new Response(JSON.stringify(req({ model: "m/one" })), { status: 200 });
    }
    if (url.endsWith("/api/relay/answer")) {
      answers.push(JSON.parse(init.body));
      return new Response("{}", { status: 200 });
    }
    if (url.includes("openrouter")) {
      await new Promise((resolve) => setTimeout(resolve, 100));
      return new Response(JSON.stringify({ choices: [], usage: { cost: 0.001 } }), { status: 200 });
    }
    return new Response("{}", { status: 200 });
  };
  await relay.start();
  await new Promise((resolve) => setTimeout(resolve, 20));
  await relay.drain(5000);
  assert.equal(answers.length, 1);
  assert.equal(answers[0].status, 200);
});

test("hello reports details and never the key; a 501 stops the relay with the reason", async () => {
  const { relay, sent } = await setup(["--spend-cap", "2", "--models", "a,b"]);
  await relay.hello();
  const hello = JSON.parse(sent[0].init.body);
  // The program's own id goes along, so Ambient's logs can tell programs apart.
  assert.deepEqual(Object.keys(hello).sort(), ["client", "instance", "models", "provider_base_url", "spend_cap_usd", "spent_usd", "version"]);
  assert.match(hello.instance, new RegExp(`^${process.pid}-`));
  assert.deepEqual(hello.models, ["a", "b"]);
  relay.fetch = async () => new Response("{}", { status: 501 });
  relay.running = true;
  assert.equal(await relay.hello(), false);
  assert.equal(relay.running, false);
  assert.match(relay.stopped, /does not offer relays/);
});

const sse = (lines) =>
  new Response(lines.map((l) => `${l}\n\n`).join(""), {
    status: 200,
    headers: { "content-type": "text/event-stream" },
  });

test("a streamed answer is put back together and sent whole", async () => {
  const { relay, answers, config } = await setup();
  const chunks = [
    ": OPENROUTER PROCESSING",
    `data: ${JSON.stringify({ id: "gen-1", model: "z-ai/glm-5.3-flash", provider: "Z.AI", choices: [{ index: 0, delta: { role: "assistant", reasoning: "Look at " } }] })}`,
    `data: ${JSON.stringify({ choices: [{ index: 0, delta: { reasoning: "the start." } }] })}`,
    `data: ${JSON.stringify({ choices: [{ index: 0, delta: { tool_calls: [{ index: 0, id: "call_a", type: "function", function: { name: "get_frames", arguments: '{"start":' } }] } }] })}`,
    `data: ${JSON.stringify({ choices: [{ index: 0, delta: { tool_calls: [{ index: 0, function: { arguments: "0}" } }, { index: 1, id: "call_b", function: { name: "focus_clip", arguments: "{}" } }] } }] })}`,
    `data: ${JSON.stringify({ choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }] })}`,
    `data: ${JSON.stringify({ choices: [], usage: { prompt_tokens: 900, completion_tokens: 40, cost: 0.0003 } })}`,
    "data: [DONE]",
  ];
  relay.fetch = async (url, init) => {
    if (url.includes("openrouter")) {
      return sse(chunks);
    }
    answers.push(JSON.parse(init.body));
    return new Response("{}", { status: 200 });
  };
  await relay.handle(req({ model: "z-ai/glm-5.3-flash", messages: [] }));
  const body = answers[0].body;
  assert.equal(answers[0].status, 200);
  assert.equal(body.id, "gen-1");
  assert.equal(body.provider, "Z.AI");
  const msg = body.choices[0].message;
  assert.equal(msg.content, null);
  assert.equal(msg.reasoning, "Look at the start.");
  assert.deepEqual(msg.tool_calls, [
    { id: "call_a", type: "function", function: { name: "get_frames", arguments: '{"start":0}' } },
    { id: "call_b", type: "function", function: { name: "focus_clip", arguments: "{}" } },
  ]);
  assert.equal(body.choices[0].finish_reason, "tool_calls");
  assert.equal(body.usage.cost, 0.0003);
  assert.equal(body.streamed, undefined);
  assert.equal(relay.spent, 0.0003);
  const log = (await readFile(config.logFile, "utf8")).trim().split("\n").map((l) => JSON.parse(l));
  assert.equal(log.at(-1).streamed, true);
});

test("an error the provider streams partway through becomes the answer", async () => {
  const text = (lines) => sse(lines).body;
  const partial = await assemble(
    text([
      `data: ${JSON.stringify({ id: "gen-2", choices: [{ index: 0, delta: { content: "Half" } }] })}`,
      `data: ${JSON.stringify({ error: { code: 504, message: "A Timeout Occurred" } })}`,
    ])
  );
  assert.equal(partial.error.message, "A Timeout Occurred");
  assert.equal(partial.choices, undefined);
  const empty = await assemble(text(["data: [DONE]"]));
  assert.match(empty.error.message, /ended without an answer/);
  // Content split across network reads, with CRLF line ends.
  const enc = new TextEncoder();
  const split = new ReadableStream({
    start(c) {
      c.enqueue(enc.encode('data: {"choices":[{"index":0,"delta":{"content":"Hel'));
      c.enqueue(enc.encode('lo"}}]}\r\n\r\ndata: {"choices":[{"index":0,"delta":{"content":" there"},"finish_reason":"stop"}]}\r\n'));
      c.close();
    },
  });
  const whole = await assemble(split);
  assert.equal(whole.choices[0].message.content, "Hello there");
  assert.equal(whole.choices[0].finish_reason, "stop");
});
