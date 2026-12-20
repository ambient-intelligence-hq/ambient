import assert from "node:assert/strict";
import { test } from "node:test";
import { configError, loadConfig } from "../src/config.mjs";
import { connectTool, Forwarder, sseData } from "../src/forward.mjs";

const config = loadConfig(["--url", "https://studio.example/", "--token", "amb_tok"], {});

function make({ reply, local } = {}) {
  const out = [];
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init, message: JSON.parse(init.body) });
    return reply(JSON.parse(init.body));
  };
  const f = new Forwarder(config, {
    fetchImpl,
    write: (s) => out.push(JSON.parse(s)),
    local: local ?? { has: () => false, list: () => [], call: async () => ({}) },
  });
  return { f, out, calls };
}

const jsonReply = (body, headers = {}) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json", ...headers } });

test("forwards a request with the token and passes the answer back unchanged", async () => {
  const tools = [{ name: "search_moments", inputSchema: { type: "object" } }];
  const { f, out, calls } = make({ reply: (m) => jsonReply({ jsonrpc: "2.0", id: m.id, result: { tools } }) });
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list" }));
  assert.equal(calls[0].url, "https://studio.example/api/mcp");
  assert.equal(calls[0].init.headers.authorization, "Bearer amb_tok");
  assert.deepEqual(out[0], { jsonrpc: "2.0", id: 1, result: { tools } });
});

test("keeps the session id from initialize and sends it after", async () => {
  const { f, calls } = make({
    reply: (m) => jsonReply({ jsonrpc: "2.0", id: m.id, result: { protocolVersion: "2025-06-18" } }, { "mcp-session-id": "mcp_abc" }),
  });
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: {} }));
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list" }));
  assert.equal(calls[1].init.headers["mcp-session-id"], "mcp_abc");
  assert.equal(calls[1].init.headers["mcp-protocol-version"], "2025-06-18");
});

test("an event-stream answer passes progress through and then the answer", async () => {
  const stream =
    'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{"progress":1}}\n\n' +
    'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"content":[{"type":"text","text":"done"}]}}\n\n';
  const { f, out } = make({
    reply: () => new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } }),
  });
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", id: 7, method: "tools/call", params: { name: "analyze_video" } }));
  assert.equal(out[0].method, "notifications/progress");
  assert.equal(out[1].result.content[0].text, "done");
});

test("notifications get no answer; a 202 writes nothing", async () => {
  const { f, out } = make({ reply: () => new Response(null, { status: 202 }) });
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }));
  assert.equal(out.length, 0);
});

test("adds local tools to the list and answers them here", async () => {
  const local = {
    has: (n) => n === "connect_model_key",
    list: () => [connectTool()],
    call: async () => ({ content: [{ type: "text", text: "connected" }] }),
  };
  const { f, out, calls } = make({ reply: (m) => jsonReply({ jsonrpc: "2.0", id: m.id, result: { tools: [{ name: "a" }] } }), local });
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list" }));
  assert.deepEqual(out[0].result.tools.map((t) => t.name), ["a", "connect_model_key"]);
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/call", params: { name: "connect_model_key" } }));
  assert.equal(calls.length, 1); // not forwarded
  assert.equal(out[1].result.content[0].text, "connected");
});

test("an unreachable Studio is a JSON-RPC error for that request", async () => {
  const { f, out } = make({
    reply: () => {
      throw new TypeError("fetch failed");
    },
  });
  await f.handleLine(JSON.stringify({ jsonrpc: "2.0", id: 3, method: "tools/list" }));
  assert.equal(out[0].id, 3);
  assert.match(out[0].error.message, /Could not reach Ambient/);
});

test("sse parser joins multi-line data and handles split chunks", async () => {
  async function* chunks() {
    const enc = new TextEncoder();
    yield enc.encode("data: a\r\nda");
    yield enc.encode("ta: b\r\n\r\ndata: c\n\n");
  }
  const got = [];
  for await (const d of sseData(chunks())) {
    got.push(d);
  }
  assert.deepEqual(got, ["a\nb", "c"]);
});

test("settings refuse a plain-http Studio or provider away from localhost", () => {
  assert.match(configError(loadConfig(["--url", "http://studio.example", "--token", "t"], {})), /https/);
  assert.equal(configError(loadConfig(["--url", "http://localhost:3000", "--token", "t"], {})), null);
  assert.match(configError(loadConfig(["--url", "https://s.example"], {})), /token/);
  assert.match(
    configError(loadConfig(["--url", "https://s.example", "--token", "t", "--provider-url", "http://p.example/v1"], {})),
    /provider-url/
  );
});
