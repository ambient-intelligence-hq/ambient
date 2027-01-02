// Starts the program: the MCP forwarder on stdio, and the relay once a key is
// there. Everything this program says for people goes to stderr; stdout
// carries only MCP messages.

import { createInterface } from "node:readline";
import { configError, help, loadConfig } from "./config.mjs";
import { connectTool, Forwarder } from "./forward.mjs";
import { forgetKey, keyHint, loadKey, saveKey, signInWithOpenRouter } from "./key.mjs";
import { RelayLock, spentToday } from "./lock.mjs";
import { Relay } from "./relay.mjs";

const say = (line) => process.stderr.write(`${line}\n`);

const TAKEOVER_EVERY_MS = 15_000;
const REFUSED_RETRY_MS = 300_000;

const openRouterProvider = (config) => new URL(config.providerUrl).hostname === "openrouter.ai";

async function login(config, { waitMs = 120_000 } = {}) {
  if (!openRouterProvider(config)) {
    throw new Error(
      `Sign-in works with OpenRouter only. For ${config.providerUrl}, set AMBIENT_PROVIDER_KEY to your key instead.`
    );
  }
  const { key } = await signInWithOpenRouter({
    limitUsd: config.loginLimit,
    waitMs,
    onLink: (link) => say(`Opening OpenRouter to connect a key. If no browser opens, go to:\n  ${link}`),
  });
  await saveKey(config, key);
  return key;
}

// What the program that may run the relay checks every TAKEOVER_EVERY_MS:
// - not holding the lock: take it once the holder has exited, and start the relay;
// - holding it with no relay (no key when it started): start one once a key is saved;
// - holding it with a relay Studio refused (no member keys yet, a token it does
//   not accept): try again every `retryMs`, since that can change without a restart.
export function relayKeeper({
  lock,
  takeLock,
  current,
  startRelay,
  reloadKey,
  say,
  retryMs = REFUSED_RETRY_MS,
  now = Date.now,
}) {
  let busy = false;
  return async () => {
    if (busy) {
      return;
    }
    busy = true;
    try {
      if (!lock.held) {
        if (!(await takeLock())) {
          return;
        }
        say("[ambient] the program running the relay exited: this one runs it now.");
      }
      const relay = current();
      if (relay?.running) {
        return;
      }
      if (relay?.stopped && now() - (relay.stoppedAt ?? 0) < retryMs) {
        return;
      }
      const key = await reloadKey();
      if (key) {
        if (relay?.stopped) {
          say("[ambient] trying the relay again, since Studio refused it last time.");
        }
        await startRelay(key);
      }
    } finally {
      busy = false;
    }
  };
}

async function serve(config) {
  let relay = null;
  let connecting = null;
  const lock = new RelayLock(config);
  let otherHolder = null; // the program running this computer's relay, when not this one
  const reloadKey = async () => (await loadKey(config))?.key ?? null;

  const startRelay = async (key) => {
    if (!config.relay || !lock.held) {
      return;
    }
    relay?.stop();
    relay = new Relay(config, { key, reloadKey, log: say });
    await relay.start();
  };

  // Only one program on this computer runs the relay for this Studio and token.
  const takeLock = async () => {
    if (await lock.acquire()) {
      otherHolder = null;
      return true;
    }
    otherHolder = await lock.holder();
    return false;
  };

  const found = await loadKey(config);
  if (config.relay && (await takeLock())) {
    if (found) {
      await startRelay(found.key);
    } else {
      say("[ambient] no model key yet: tools work, and model calls stay on Ambient's side until you connect one (ambient-mcp login, or the connect_model_key tool).");
    }
  } else if (config.relay) {
    say(
      `[ambient] the relay already runs in another program on this computer (pid ${otherHolder?.pid ?? "?"}): this one forwards tools only, and takes over the relay if that program exits.`
    );
  }
  // Take over the relay when the program that runs it exits; start it when a
  // key is saved later; try again now and then when Studio refused it.
  const tick = relayKeeper({ lock, takeLock, current: () => relay, startRelay, reloadKey, say });
  const takeover = config.relay ? setInterval(tick, TAKEOVER_EVERY_MS) : null;
  takeover?.unref();

  const hasKey = () => Boolean(relay?.key);
  const local = {
    has: (name) => name === "connect_model_key" && config.relay,
    // Offered while there is no key, so agents see it when it is useful.
    // (Not while another program runs the relay: that one has the key.)
    list: () => (config.relay && !hasKey() && !otherHolder ? [connectTool()] : []),
    async call() {
      if (!lock.held && otherHolder) {
        // The relay runs in another program and reads the saved key before each call.
        connecting ??= login(config).finally(() => {
          connecting = null;
        });
        const key = await connecting;
        return {
          content: [
            {
              type: "text",
              text: `Model key connected (${keyHint(key)}) and saved on this computer. The relay runs in another program here (pid ${otherHolder.pid}) and uses the new key from its next call.`,
            },
          ],
        };
      }
      if (hasKey() && relay.running) {
        return {
          content: [{ type: "text", text: `A model key is already connected (${keyHint(relay.key)}), calling ${config.providerUrl}.` }],
        };
      }
      if (relay?.stopped) {
        return { content: [{ type: "text", text: relay.stopped }], isError: true };
      }
      connecting ??= login(config).finally(() => {
        connecting = null;
      });
      const key = await connecting;
      await startRelay(key);
      if (relay?.stopped) {
        return { content: [{ type: "text", text: `The key is saved, but ${relay.stopped}` }], isError: true };
      }
      return {
        content: [
          {
            type: "text",
            text: `Model key connected (${keyHint(key)}) and saved on this computer. Model calls Ambient makes for the user now run on it. Runs waiting for the relay resume on their own.`,
          },
        ],
      };
    },
  };

  const forwarder = new Forwarder(config, { write: (s) => process.stdout.write(s), local });
  const rl = createInterface({ input: process.stdin, crlfDelay: Number.POSITIVE_INFINITY });
  const inflight = new Set();
  rl.on("line", (line) => {
    // Each message on its own: a slow tool call does not hold up the rest.
    const p = forwarder.handleLine(line).catch((error) => say(`[ambient] ${error.message}`));
    inflight.add(p);
    p.finally(() => inflight.delete(p));
  });
  await new Promise((resolve) => rl.on("close", resolve));
  // The agent closed stdin: finish what is in flight, then stop. The relay
  // answers the calls it has before it goes, and another program takes over.
  await Promise.allSettled([...inflight]);
  clearInterval(takeover);
  await relay?.drain();
  await lock.release();
}

export async function main(argv = process.argv.slice(2)) {
  const config = loadConfig(argv);
  if (config.help || config.command === "help") {
    process.stdout.write(help());
    return 0;
  }
  if (config.command === "login") {
    try {
      const key = await login(config, { waitMs: 300_000 });
      say(`Key saved (${keyHint(key)}) in ${config.keyFile}. It goes only to ${config.providerUrl}.`);
      return 0;
    } catch (error) {
      say(`Not connected: ${error.message}`);
      return 1;
    }
  }
  if (config.command === "logout") {
    await forgetKey(config);
    say(`Removed ${config.keyFile}. (A key on OpenRouter stays valid until you delete it there: https://openrouter.ai/settings/keys)`);
    return 0;
  }
  if (config.command === "status") {
    const found = await loadKey(config);
    say(`Studio:    ${config.url || "(not set)"}`);
    say(`Token:     ${config.token ? "set" : "(not set)"}`);
    say(`Provider:  ${config.providerUrl}`);
    say(`Key:       ${found ? `${keyHint(found.key)} from ${found.source}` : "none"}`);
    const today = await spentToday(config.logFile);
    say(`Spend cap: ${config.spendCap ? `$${config.spendCap} a day` : "none"} ($${today.toFixed(4)} spent today)`);
    const holder = await new RelayLock(config).holder();
    say(`Relay:     ${holder ? `runs in pid ${holder.pid}, since ${holder.at}` : "not running on this computer"}`);
    say(`Models:    ${config.models.length ? config.models.join(", ") : "any"}`);
    say(`Call log:  ${config.logFile}`);
    return 0;
  }
  if (config.command !== "serve") {
    say(`Unknown command: ${config.command}\n`);
    say(help());
    return 2;
  }
  const problem = configError(config);
  if (problem) {
    say(problem);
    return 2;
  }
  await serve(config);
  return 0;
}
