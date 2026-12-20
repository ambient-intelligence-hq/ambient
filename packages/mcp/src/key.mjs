// The model key: where it comes from and where it is kept. It is only ever
// put in the Authorization header of requests to the provider (relay.mjs).

import { spawn } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import { chmod, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { dirname } from "node:path";

const OPENROUTER = "https://openrouter.ai";

// The key from the environment, else the saved one, else null.
export async function loadKey(config) {
  if (config.envKey) {
    return { key: config.envKey, source: "environment" };
  }
  try {
    const saved = JSON.parse(await readFile(config.keyFile, "utf8"));
    if (typeof saved.key === "string" && saved.key) {
      return { key: saved.key, source: config.keyFile, savedAt: saved.saved_at };
    }
  } catch {
    // none saved
  }
  return null;
}

export async function saveKey(config, key) {
  await mkdir(dirname(config.keyFile), { recursive: true, mode: 0o700 });
  await writeFile(
    config.keyFile,
    `${JSON.stringify({ key, provider: "openrouter", saved_at: new Date().toISOString() })}\n`,
    { mode: 0o600 }
  );
  // writeFile keeps the mode of a file that already exists.
  await chmod(config.keyFile, 0o600);
}

export async function forgetKey(config) {
  await rm(config.keyFile, { force: true });
}

// The key's last four characters, to show which one is in use.
export const keyHint = (key) => (key ? `…${key.slice(-4)}` : "none");

export function openInBrowser(url) {
  const [cmd, args] =
    process.platform === "darwin"
      ? ["open", [url]]
      : process.platform === "win32"
        ? ["cmd", ["/c", "start", "", url]]
        : ["xdg-open", [url]];
  try {
    const child = spawn(cmd, args, { detached: true, stdio: "ignore" });
    child.on("error", () => undefined);
    child.unref();
    return true;
  } catch {
    return false;
  }
}

const base64url = (buf) => buf.toString("base64url");

// OpenRouter sign-in (their OAuth PKCE): a page on this machine receives the
// code, which is exchanged for a key on the user's OpenRouter account. The
// link suggests a label, a spending limit and an expiry; the user can change
// them on OpenRouter's approval page.
//
// Resolves with { key } once approved, or rejects after `waitMs`. `onLink` gets
// the address to open (shown to the user when no browser can be opened).
export function signInWithOpenRouter({
  limitUsd = 5,
  expiration = "30-days",
  waitMs = 120_000,
  onLink = () => undefined,
  open = openInBrowser,
  fetchImpl = fetch,
} = {}) {
  const verifier = base64url(randomBytes(32));
  const challenge = base64url(createHash("sha256").update(verifier).digest());
  const state = base64url(randomBytes(12));
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (error, value) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      server.close();
      error ? reject(error) : resolve(value);
    };
    const server = createServer(async (req, res) => {
      const u = new URL(req.url ?? "/", "http://localhost");
      if (u.pathname !== `/callback/${state}`) {
        res.writeHead(404).end();
        return;
      }
      const code = u.searchParams.get("code");
      if (!code) {
        res.writeHead(400, { "content-type": "text/plain" }).end("No code came back from OpenRouter.");
        return;
      }
      try {
        const r = await fetchImpl(`${OPENROUTER}/api/v1/auth/keys`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ code, code_verifier: verifier, code_challenge_method: "S256" }),
        });
        const body = await r.json().catch(() => ({}));
        if (!r.ok || typeof body.key !== "string") {
          throw new Error(`OpenRouter did not give a key (HTTP ${r.status})`);
        }
        res
          .writeHead(200, { "content-type": "text/html; charset=utf-8" })
          .end(
            "<!doctype html><title>Ambient</title><body style='font:16px system-ui;margin:4rem'>" +
              "<h1>Key connected</h1><p>Your OpenRouter key is saved on this computer. You can close this tab.</p></body>"
          );
        finish(null, { key: body.key });
      } catch (error) {
        res.writeHead(502, { "content-type": "text/plain" }).end(String(error.message));
        finish(error);
      }
    });
    const timer = setTimeout(
      () => finish(new Error(`no approval within ${Math.round(waitMs / 1000)} s`)),
      waitMs
    );
    server.on("error", (error) => finish(error));
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      const link = new URL(`${OPENROUTER}/auth`);
      link.searchParams.set("callback_url", `http://localhost:${port}/callback/${state}`);
      link.searchParams.set("code_challenge", challenge);
      link.searchParams.set("code_challenge_method", "S256");
      link.searchParams.set("key_label", "Ambient");
      if (limitUsd > 0) {
        link.searchParams.set("limit", String(limitUsd));
      }
      link.searchParams.set("expiration", expiration);
      onLink(link.toString());
      open(link.toString());
    });
  });
}
