import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { appendFile, mkdir, mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { loadConfig } from "../src/config.mjs";
import { RelayLock, spentToday } from "../src/lock.mjs";

async function config(extra = []) {
  const dir = await mkdtemp(join(tmpdir(), "ambient-mcp-lock-"));
  return loadConfig(["--url", "https://studio.example", "--token", "amb_tok", ...extra], { XDG_CONFIG_HOME: dir });
}

test("one program holds the relay; another takes over once it lets go", async () => {
  const c = await config();
  const first = new RelayLock(c);
  const second = new RelayLock(c, { pid: process.pid + 1 });
  assert.equal(await first.acquire(), true);
  assert.equal(await second.acquire(), false);
  assert.equal((await second.holder()).pid, process.pid);
  await first.release();
  assert.equal(await second.acquire(), true);
  assert.equal((await first.holder()).pid, process.pid + 1);
});

test("a lock left by a program that is gone is taken", async () => {
  const c = await config();
  // A process that has exited: its pid is free.
  const child = spawn(process.execPath, ["-e", ""]);
  await new Promise((resolve) => child.on("exit", resolve));
  const stale = new RelayLock(c, { pid: child.pid });
  await mkdir(dirname(stale.path), { recursive: true });
  await writeFile(stale.path, JSON.stringify({ pid: child.pid, at: "2026-01-01T00:00:00Z" }));
  const lock = new RelayLock(c);
  assert.equal(await lock.acquire(), true);
  assert.equal((await lock.holder()).pid, process.pid);
  await lock.release();
});

test("each Studio and token has its own relay", async () => {
  const a = await config();
  const b = { ...a, token: "amb_other" };
  assert.notEqual(new RelayLock(a).path, new RelayLock(b).path);
});

test("today's spend is summed from every program's answered calls", async () => {
  const c = await config();
  const now = new Date("2026-12-19T10:00:00");
  const line = (at, event, cost) => `${JSON.stringify({ at, instance: "x", event, cost_usd: cost })}\n`;
  assert.equal(await spentToday(c.logFile, now), 0); // no log yet
  await mkdir(dirname(c.logFile), { recursive: true });
  await appendFile(c.logFile, line(new Date("2026-12-19T08:00:00").toISOString(), "answered", 0.25));
  await appendFile(c.logFile, line(new Date("2026-12-19T09:00:00").toISOString(), "answered", 0.5));
  await appendFile(c.logFile, line(new Date("2026-12-19T09:30:00").toISOString(), "taken", 9));
  await appendFile(c.logFile, line(new Date("2026-12-18T09:00:00").toISOString(), "answered", 4));
  await appendFile(c.logFile, '{"at": "2026-12-19T09:00:00Z", "event": "answered", "cost_u');
  assert.equal(await spentToday(c.logFile, now), 0.75);
});
