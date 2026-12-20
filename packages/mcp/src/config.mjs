// Settings, from flags or the environment, and where files are kept.

import { homedir } from "node:os";
import { join } from "node:path";

export const VERSION = "0.1.0";
export const CLIENT = "@ambientintelligence/mcp";

const HELP = `ambient-mcp: Ambient's tools for your coding agent, over MCP (stdio).

Model calls Ambient makes for you (agent steps in jobs, video questions)
come to this program, which adds your model key and calls your provider.
Your key stays on this machine: it goes to your provider and nowhere else.

Usage:
  ambient-mcp --url https://<studio> --token amb_…     run (your agent starts this)
  ambient-mcp login                                    connect an OpenRouter key
  ambient-mcp logout                                   forget the saved key
  ambient-mcp status                                   show settings and the key's state

Settings (flag, or the environment variable in brackets):
  --url           [AMBIENT_URL]            the Studio's address
  --token         [AMBIENT_TOKEN]          your personal access token (Connect page)
  --provider-url  [AMBIENT_PROVIDER_URL]   default https://openrouter.ai/api/v1
  --spend-cap     [AMBIENT_SPEND_CAP_USD]  refuse model calls once this much is
                                           spent today on this computer (0 = no cap)
  --models        [AMBIENT_MODELS]         comma-separated; refuse any other model
  --parallel      [AMBIENT_PARALLEL]       model calls at once (default 4)
  --no-relay      [AMBIENT_NO_RELAY=1]     forward the tools only; make no model calls
  --login-limit   [AMBIENT_LOGIN_LIMIT_USD] the limit to suggest on a new
                                           OpenRouter key (default 5)

The key: AMBIENT_PROVIDER_KEY (or OPENROUTER_API_KEY), else the one saved by
'login' or by the connect_model_key tool, in ${join("~", ".config", "ambient-mcp", "key.json")}.
The relay reads it again before each call, so a new login takes effect at once.

Each coding-agent session starts its own copy of this program, but only one
runs the relay for a Studio and token on this computer; the others forward
tools only, and one takes over when it exits.
`;

export const help = () => HELP;

function flags(argv) {
  const out = { _: [] };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (!a.startsWith("--")) {
      out._.push(a);
      continue;
    }
    const eq = a.indexOf("=");
    if (eq > 0) {
      out[a.slice(2, eq)] = a.slice(eq + 1);
    } else if (a === "--no-relay" || a === "--help") {
      out[a.slice(2)] = true;
    } else {
      out[a.slice(2)] = argv[i + 1];
      i += 1;
    }
  }
  return out;
}

const number = (value, fallback) => {
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : fallback;
};

export function configDir(env = process.env) {
  const base = env.XDG_CONFIG_HOME || join(homedir(), ".config");
  return join(base, "ambient-mcp");
}

export function loadConfig(argv = process.argv.slice(2), env = process.env) {
  const f = flags(argv);
  const dir = configDir(env);
  const url = String(f.url ?? env.AMBIENT_URL ?? "").replace(/\/+$/, "");
  const models = String(f.models ?? env.AMBIENT_MODELS ?? "")
    .split(",")
    .map((m) => m.trim())
    .filter(Boolean);
  return {
    command: f._[0] ?? "serve",
    help: Boolean(f.help),
    url,
    token: String(f.token ?? env.AMBIENT_TOKEN ?? ""),
    providerUrl: String(
      f["provider-url"] ?? env.AMBIENT_PROVIDER_URL ?? "https://openrouter.ai/api/v1"
    ).replace(/\/+$/, ""),
    envKey: env.AMBIENT_PROVIDER_KEY || env.OPENROUTER_API_KEY || "",
    spendCap: number(f["spend-cap"] ?? env.AMBIENT_SPEND_CAP_USD, 0),
    models,
    parallel: Math.max(1, Math.min(16, Math.floor(number(f.parallel ?? env.AMBIENT_PARALLEL, 4)) || 4)),
    relay: !(f["no-relay"] || env.AMBIENT_NO_RELAY === "1"),
    loginLimit: number(f["login-limit"] ?? env.AMBIENT_LOGIN_LIMIT_USD, 5),
    keyFile: join(dir, "key.json"),
    logFile: join(dir, "calls.jsonl"),
  };
}

// Problems that stop the program from running at all.
export function configError(config) {
  if (!config.url) {
    return "Set the Studio's address: --url https://<studio> (or AMBIENT_URL).";
  }
  let u;
  try {
    u = new URL(config.url);
  } catch {
    return `--url is not an address: ${config.url}`;
  }
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
  if (u.protocol !== "https:" && !(local && u.protocol === "http:")) {
    return "--url must be https:// (http:// only for localhost), so the token is never sent in the clear.";
  }
  if (!config.token) {
    return "Set your personal access token: --token amb_… (or AMBIENT_TOKEN). Make one on the Studio's Connect page.";
  }
  try {
    const p = new URL(config.providerUrl);
    if (p.protocol !== "https:" && !["localhost", "127.0.0.1", "[::1]"].includes(p.hostname)) {
      return "--provider-url must be https:// (http:// only for localhost), so your key is never sent in the clear.";
    }
  } catch {
    return `--provider-url is not an address: ${config.providerUrl}`;
  }
  return null;
}
