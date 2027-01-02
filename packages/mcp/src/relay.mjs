// The relay: takes model requests Ambient makes for you, adds your key, calls
// your provider and sends the answer back. It opens every connection itself,
// so nothing on this machine accepts connections from Ambient.
//
//   Studio /api/relay/next     wait for a request (long poll, several at once)
//   provider /chat/completions the request, with your key
//   Studio /api/relay/answer   the provider's answer, as it came
//   Studio /api/relay/hello    every 15 s: the provider address, models, cap,
//                              spend (never the key)
//
// Before each call it checks the request: a chat completion and nothing else,
// a model you allow, under your spend cap (today's spend on this machine, from
// the call log), with a key the provider has not refused. Otherwise it answers
// "refused" with the reason, and Ambient's run pauses with that reason.
//
// It reads the saved key again before each call, so `ambient-mcp login` takes
// effect at once.

import { randomUUID } from "node:crypto";
import { appendFile, mkdir } from "node:fs/promises";
import { dirname } from "node:path";
import { CLIENT, VERSION } from "./config.mjs";
import { keyHint } from "./key.mjs";
import { spentToday } from "./lock.mjs";

const HELLO_EVERY_MS = 15_000; // Ambient counts a relay gone after 40 s of silence
const WAIT_SECONDS = 25;
const PROVIDER_TIMEOUT_MS = 600_000;
const RETRY_MS = 3_000;
const DRAIN_MS = 120_000; // on exit, how long calls in flight may take to finish

// What a provider's error says, without what it quotes: its message and code.
// A moderation error can carry the flagged input itself (OpenRouter's
// `metadata.flagged_input`), and that text says nothing about the key.
function errorSaid(body) {
  if (typeof body === "string") {
    return body;
  }
  const err = body?.error;
  if (typeof err === "string") {
    return err;
  }
  if (err && typeof err === "object") {
    return [err.message, err.code, err.type].filter((v) => typeof v === "string" || typeof v === "number").join(" ");
  }
  return JSON.stringify(body ?? "");
}

// A refusal of what was sent (a flagged or blocked input), which is about this
// one call whatever the status.
export function contentRefusal(body) {
  const err = body && typeof body === "object" ? body.error : null;
  if (err && typeof err === "object" && err.metadata && (err.metadata.reasons || err.metadata.flagged_input)) {
    return true;
  }
  return /flagged|moderat|blocked|violat|safety|content polic/i.test(errorSaid(body));
}

// A provider answer that means the key itself is refused, not this one call:
// 401 (invalid), 402 (out of credit), 403 about the key or its limit (OpenRouter
// also answers 403 for a flagged input, which is about the call).
export function keyRefusal(status, body) {
  const text = errorSaid(body);
  const said = text.slice(0, 300);
  if (status === 403 && contentRefusal(body)) {
    return null;
  }
  if (status === 401) {
    return `the provider does not accept this key (401: ${said})`;
  }
  if (status === 402) {
    return `the provider says the account is out of credit (402: ${said})`;
  }
  if (status === 403 && /key|limit|credit/i.test(text)) {
    return `the provider refused this key (403: ${said})`;
  }
  return null;
}

// The provider calls this program makes, by path. A chat completion is streamed
// (see handle); any other is one request and one whole answer. A path that is
// not here is refused: the key goes only to calls this program knows.
export const PATHS = { "/chat/completions": { stream: true }, "/decisions": { stream: false } };

export class Relay {
  constructor(
    config,
    { key, reloadKey = null, fetchImpl = fetch, log = (line) => process.stderr.write(`${line}\n`) } = {}
  ) {
    this.config = config;
    this.provider = new URL(config.providerUrl);
    this.endpoint = `${config.providerUrl}/chat/completions`;
    this.key = key;
    // Reads the saved key again (null when there is none): a new login is used
    // from the next call, and a refused key is replaced without a restart.
    this.reloadKey = reloadKey;
    this.keyRefused = null; // why the provider refused this key, until it changes
    this.fetch = fetchImpl;
    this.log = log;
    this.spent = 0;
    this.calls = 0;
    this.running = false;
    this.stopped = null; // why the relay stopped itself, if it did
    this.aborts = new Set();
    // This program's own id, sent with every call so Ambient's logs can say
    // which program took a request (several can run for one user).
    this.instance = `${process.pid}-${randomUUID().slice(0, 6)}`;
  }

  studio(path, init = {}) {
    const ac = new AbortController();
    this.aborts.add(ac);
    const timer = setTimeout(() => ac.abort(), init.timeoutMs ?? 40_000);
    return this.fetch(`${this.config.url}/api/relay/${path}`, {
      ...init,
      headers: {
        authorization: `Bearer ${this.config.token}`,
        "content-type": "application/json",
        ...(init.headers ?? {}),
      },
      signal: ac.signal,
    }).finally(() => {
      clearTimeout(timer);
      this.aborts.delete(ac);
    });
  }

  details() {
    const out = {
      provider_base_url: this.config.providerUrl,
      client: CLIENT,
      version: VERSION,
      spent_usd: Math.round(this.spent * 1e6) / 1e6,
    };
    if (this.config.spendCap) {
      out.spend_cap_usd = this.config.spendCap;
    }
    if (this.config.models.length) {
      out.models = this.config.models;
    }
    return out;
  }

  // A reply from Studio that means the relay cannot work at all: stop and say why.
  fatal(res) {
    if (res.status === 401) {
      return "Studio refused the token (401): make a new one on the Connect page.";
    }
    if (res.status === 501) {
      return "This Studio does not offer relays (it has no member keys), so model calls stay on its own key.";
    }
    if (res.status === 403) {
      return "Studio does not allow this token to run a relay (403).";
    }
    return null;
  }

  async hello() {
    const res = await this.studio("hello", {
      method: "POST",
      body: JSON.stringify({ ...this.details(), instance: this.instance }),
    });
    const why = this.fatal(res);
    if (why) {
      this.stop(why);
      return false;
    }
    if (!res.ok) {
      throw new Error(`hello: HTTP ${res.status}`);
    }
    return true;
  }

  // Why a request is refused, or null to make the call.
  refuseReason(req) {
    if (!Object.hasOwn(PATHS, req.path)) {
      return `this relay makes these calls only: ${Object.keys(PATHS).join(", ")}; not ${JSON.stringify(req.path)}`;
    }
    const body = req.body;
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return "the request has no body";
    }
    if (typeof body.model !== "string" || !body.model) {
      return "the request names no model";
    }
    if (this.config.models.length && !this.config.models.includes(body.model)) {
      return `model ${body.model} is not in this relay's allowed models (${this.config.models.join(", ")})`;
    }
    if (this.config.spendCap && this.spent >= this.config.spendCap) {
      return `spend cap reached: $${this.spent.toFixed(4)} of $${this.config.spendCap.toFixed(2)} spent today on this computer (--spend-cap)`;
    }
    if (this.keyRefused) {
      return `${this.keyRefused}. Connect a working key with 'ambient-mcp login' (or the connect_model_key tool); the relay uses it from the next call.`;
    }
    return null;
  }

  // Takes up a key saved since the last call (a new login).
  async freshKey() {
    if (!this.reloadKey) {
      return;
    }
    let key = null;
    try {
      key = await this.reloadKey();
    } catch {
      return;
    }
    if (key && key !== this.key) {
      this.key = key;
      this.keyRefused = null;
      this.log(`[relay] using the newly saved key (${keyHint(key)})`);
      await this.record({ event: "key_changed", key: keyHint(key) });
    }
  }

  async answer(id, payload) {
    const res = await this.studio("answer", {
      method: "POST",
      body: JSON.stringify({ id, ...payload, instance: this.instance }),
    });
    if (res.status === 404) {
      this.log(`[relay] ${id}: Ambient stopped waiting for this answer`);
      await this.record({ event: "answer_late", request: id });
      return;
    }
    if (!res.ok) {
      await this.record({ event: "answer_failed", request: id, status: res.status });
      throw new Error(`answer: HTTP ${res.status}`);
    }
  }

  async handle(req) {
    await this.freshKey();
    const reason = this.refuseReason(req);
    if (reason) {
      this.log(`[relay] refused: ${reason}`);
      await this.answer(req.id, { refused: reason });
      return;
    }
    const body = req.body;
    await this.record({ event: "taken", request: req.id, model: body.model });
    // When data came from the provider, to tell a slow model from a stalled stream.
    const timing = { first: null, last: null, longestGap: 0 };
    // The provider streams to this program, which puts the answer together and
    // sends it back whole. Streaming keeps the provider's connection busy while
    // a model thinks for minutes: a request that returns nothing until the end
    // can be cut off by the provider (OpenRouter answered 504 after ~300 s).
    const streamed = PATHS[req.path].stream;
    const sent = streamed ? { ...body, stream: true, stream_options: { include_usage: true } } : body;
    const began = Date.now();
    let res;
    let out;
    try {
      // The only request that carries the key, and it goes to the address
      // set in this program's settings, never to one from the request.
      res = await this.fetch(streamed ? this.endpoint : `${this.config.providerUrl}${req.path}`, {
        method: "POST",
        headers: { authorization: `Bearer ${this.key}`, "content-type": "application/json" },
        body: JSON.stringify(sent),
        signal: AbortSignal.timeout(PROVIDER_TIMEOUT_MS),
      });
      const type = res.headers.get("content-type") ?? "";
      if (res.ok && type.includes("text/event-stream") && res.body) {
        out = await assemble(res.body, timing);
      } else {
        // An error, or a provider that answered whole despite stream: true.
        const text = await res.text();
        try {
          out = JSON.parse(text);
        } catch {
          out = text.slice(0, 2000);
        }
      }
    } catch (error) {
      const secs = (Date.now() - began) / 1000;
      await this.record({
        event: "error",
        request: req.id,
        model: body.model,
        seconds: Math.round(secs * 100) / 100,
        error: `${error.name}: ${error.message}`.slice(0, 300),
        ...streamTiming(timing, began),
      });
      await this.answer(req.id, { error: `${error.name}: ${error.message}` });
      return;
    }
    const refused = keyRefusal(res.status, out);
    if (refused && !this.keyRefused) {
      // Every later call would be refused the same way: refuse them here, with
      // the reason, until a new key is saved.
      this.keyRefused = refused;
      this.log(`[relay] ${refused}: refusing calls until a new key is saved`);
      await this.record({ event: "key_refused", status: res.status, key: keyHint(this.key), reason: refused });
    }
    const usage = out && typeof out === "object" ? out.usage : null;
    const cost = Number(usage?.cost) || 0;
    this.spent += cost;
    this.calls += 1;
    const seconds = Math.round((Date.now() - began) / 10) / 100;
    this.log(
      `[relay] ${body.model} ${res.status} ${seconds}s $${cost.toFixed(5)} (total $${this.spent.toFixed(4)})`
    );
    await this.record({
      event: "answered",
      request: req.id,
      model: body.model,
      status: res.status,
      seconds,
      cost_usd: cost,
      ...(streamed ? {} : { path: req.path }),
      tokens_in: usage?.prompt_tokens ?? usage?.input_tokens ?? null,
      tokens_out: usage?.completion_tokens ?? usage?.output_tokens ?? null,
      request_bytes: JSON.stringify(sent).length,
      streamed: Boolean(out?.object === "chat.completion" && out?.streamed),
      ...streamTiming(timing, began),
    });
    if (out && typeof out === "object") {
      delete out.streamed;
    }
    await this.answer(req.id, { status: res.status, body: out });
  }

  async record(entry) {
    if (!this.config.logFile) {
      return;
    }
    try {
      await mkdir(dirname(this.config.logFile), { recursive: true, mode: 0o700 });
      const line = { at: new Date().toISOString(), instance: this.instance, ...entry };
      await appendFile(this.config.logFile, `${JSON.stringify(line)}\n`, { mode: 0o600 });
    } catch {
      // a log that cannot be written stops nothing
    }
  }

  async worker() {
    while (this.running) {
      try {
        const res = await this.studio("next", {
          method: "POST",
          body: JSON.stringify({ wait: WAIT_SECONDS, instance: this.instance }),
          timeoutMs: (WAIT_SECONDS + 15) * 1000,
        });
        if (res.status === 204) {
          continue;
        }
        const why = this.fatal(res);
        if (why) {
          this.stop(why);
          return;
        }
        if (!res.ok) {
          throw new Error(`next: HTTP ${res.status}`);
        }
        await this.handle(await res.json());
      } catch (error) {
        if (!this.running) {
          return;
        }
        this.log(`[relay] ${error.message}`);
        await this.record({ event: "worker_error", error: `${error.name}: ${error.message}`.slice(0, 300) });
        await sleep(RETRY_MS);
      }
    }
  }

  async heartbeat() {
    while (this.running) {
      try {
        await this.hello();
      } catch (error) {
        if (this.running) {
          this.log(`[relay] Studio unreachable: ${error.message}`);
        }
      }
      await sleep(HELLO_EVERY_MS, () => !this.running);
    }
  }

  // Starts the relay; resolves false (with this.stopped set) if Studio says it
  // cannot run one.
  async start() {
    if (this.running) {
      return true;
    }
    this.running = true;
    this.stopped = null;
    // The cap counts today's spend by every relay on this computer, not only
    // this program's: the log they all write says what it is.
    this.spent = await spentToday(this.config.logFile);
    try {
      if (!(await this.hello())) {
        return false;
      }
    } catch (error) {
      // Studio may be starting; the heartbeat keeps trying.
      this.log(`[relay] Studio unreachable: ${error.message}`);
    }
    this.log(
      `[relay] connected to ${this.config.url}; calling ${this.config.providerUrl}` +
        (this.config.spendCap
          ? `; cap $${this.config.spendCap.toFixed(2)} a day ($${this.spent.toFixed(4)} spent today)`
          : "") +
        (this.config.models.length ? `; models ${this.config.models.join(", ")}` : "")
    );
    await this.record({ event: "start", pid: process.pid, parallel: this.config.parallel });
    this.tasks = [this.heartbeat(), ...Array.from({ length: this.config.parallel }, () => this.worker())];
    return true;
  }

  // Stops asking for requests and lets each worker finish what it has (up to
  // DRAIN_MS): a request Studio is handing out as the program exits is still
  // answered, and so is a call in flight, instead of being lost with the session.
  async drain(ms = DRAIN_MS) {
    this.running = false;
    let timer;
    await Promise.race([
      Promise.allSettled(this.tasks ?? []),
      new Promise((resolve) => {
        timer = setTimeout(resolve, ms);
      }),
    ]);
    clearTimeout(timer);
    this.stop();
  }

  stop(why = null) {
    if (why) {
      this.stopped = why;
      this.stoppedAt = Date.now();
      this.log(`[relay] stopped: ${why}`);
    }
    this.running = false;
    for (const ac of this.aborts) {
      ac.abort();
    }
  }
}

function sleep(ms, cancelled = () => false) {
  return new Promise((resolve) => {
    const step = 250;
    let left = ms;
    const tick = () => {
      left -= step;
      if (left <= 0 || cancelled()) {
        resolve();
      } else {
        setTimeout(tick, step);
      }
    };
    setTimeout(tick, Math.min(step, ms));
  });
}

// A streamed chat completion (server-sent events) put back together as the
// whole answer the provider would have sent without streaming: content,
// reasoning, tool calls (their arguments joined by index), finish reason and
// usage (the last chunk that carries it). An error the provider sends partway
// through becomes the answer, as {"error": ...}.
export async function assemble(stream, timing = null) {
  const decoder = new TextDecoder();
  const head = {};
  const choices = new Map();
  let usage = null;
  let error = null;
  let seen = false;
  let buffer = "";
  const take = (data) => {
    if (data === "[DONE]") {
      return;
    }
    let chunk;
    try {
      chunk = JSON.parse(data);
    } catch {
      return;
    }
    if (timing) {
      const now = Date.now();
      if (timing.last) {
        timing.longestGap = Math.max(timing.longestGap, now - timing.last);
      }
      timing.first ??= now;
      timing.last = now;
    }
    if (chunk.error) {
      error = chunk.error;
      return;
    }
    seen = true;
    for (const key of ["id", "model", "created", "provider"]) {
      if (chunk[key] !== undefined && head[key] === undefined) {
        head[key] = chunk[key];
      }
    }
    if (chunk.usage) {
      usage = chunk.usage;
    }
    for (const c of chunk.choices ?? []) {
      const i = c.index ?? 0;
      if (!choices.has(i)) {
        choices.set(i, { content: "", reasoning: "", calls: new Map(), finish: null });
      }
      const acc = choices.get(i);
      const d = c.delta ?? c.message ?? {};
      if (typeof d.content === "string") {
        acc.content += d.content;
      }
      const thought = d.reasoning ?? d.reasoning_content;
      if (typeof thought === "string") {
        acc.reasoning += thought;
      }
      for (const [n, tc] of (d.tool_calls ?? []).entries()) {
        const k = tc.index ?? n;
        if (!acc.calls.has(k)) {
          acc.calls.set(k, { id: undefined, type: "function", function: { name: "", arguments: "" } });
        }
        const call = acc.calls.get(k);
        if (tc.id) {
          call.id = tc.id;
        }
        if (tc.function?.name) {
          call.function.name += tc.function.name;
        }
        if (typeof tc.function?.arguments === "string") {
          call.function.arguments += tc.function.arguments;
        }
      }
      if (c.finish_reason) {
        acc.finish = c.finish_reason;
      }
    }
  };
  for await (const bytes of stream) {
    buffer += decoder.decode(bytes, { stream: true });
    let nl = buffer.indexOf("\n");
    while (nl !== -1) {
      const line = buffer.slice(0, nl).replace(/\r$/, "");
      buffer = buffer.slice(nl + 1);
      if (line.startsWith("data:")) {
        take(line.slice(5).trim());
      }
      nl = buffer.indexOf("\n");
    }
  }
  if (buffer.startsWith("data:")) {
    take(buffer.slice(5).trim());
  }
  if (error && !seen) {
    return { error };
  }
  if (error) {
    return { ...head, error };
  }
  if (!seen) {
    return { error: { message: "the provider's stream ended without an answer" } };
  }
  const out = {
    ...head,
    object: "chat.completion",
    streamed: true,
    choices: [...choices.entries()].map(([index, acc]) => {
      const message = { role: "assistant", content: acc.content || (acc.calls.size ? null : "") };
      if (acc.reasoning) {
        message.reasoning = acc.reasoning;
      }
      if (acc.calls.size) {
        message.tool_calls = [...acc.calls.values()];
      }
      return { index, message, finish_reason: acc.finish };
    }),
  };
  if (usage) {
    out.usage = usage;
  }
  return out;
}

// When the provider's data came, for the log: seconds to the first data, the
// longest silence between data, and how long since the last (for an error).
function streamTiming(timing, began) {
  const now = Date.now();
  return {
    first_data_s: timing.first ? Math.round((timing.first - began) / 100) / 10 : null,
    longest_gap_s: Math.round(timing.longestGap / 100) / 10,
    since_last_data_s: timing.last ? Math.round((now - timing.last) / 100) / 10 : null,
  };
}
