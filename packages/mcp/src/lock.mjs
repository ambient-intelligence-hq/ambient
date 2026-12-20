// One relay per machine for each Studio and token. Every coding-agent session
// starts its own copy of this program; without this, each would run a relay of
// its own, all taking the same user's calls, each with the key it read when it
// started and its own count against the spend cap. The first program takes the
// lock and runs the relay; the others forward tools only, and one of them takes
// over when the holder exits.

import { createHash } from "node:crypto";
import { readFileSync, rmSync } from "node:fs";
import { mkdir, open, readFile, rm } from "node:fs/promises";
import { dirname, join } from "node:path";

export class RelayLock {
  constructor(config, { pid = process.pid } = {}) {
    const id = createHash("sha256").update(`${config.url}\n${config.token}`).digest("hex").slice(0, 12);
    this.path = join(dirname(config.keyFile), `relay-${id}.lock`);
    this.url = config.url;
    this.pid = pid;
    this.held = false;
    this.onExit = () => this.releaseSync();
  }

  // The program holding the lock: {pid, at, url}, or null.
  async holder() {
    try {
      return JSON.parse(await readFile(this.path, "utf8"));
    } catch {
      return null;
    }
  }

  // True when this program now holds the lock.
  async acquire() {
    if (this.held) {
      return true;
    }
    await mkdir(dirname(this.path), { recursive: true, mode: 0o700 });
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        const fh = await open(this.path, "wx", 0o600);
        await fh.writeFile(JSON.stringify({ pid: this.pid, at: new Date().toISOString(), url: this.url }));
        await fh.close();
        this.held = true;
        process.on("exit", this.onExit);
        return true;
      } catch (error) {
        if (error.code !== "EEXIST") {
          throw error;
        }
      }
      const holder = await this.holder();
      if (holder && alive(holder.pid)) {
        return false;
      }
      // Left by a program that is gone: take it, unless another program did
      // so since it was read.
      const again = await this.holder();
      if (again && holder && again.at !== holder.at) {
        return false;
      }
      await rm(this.path, { force: true });
    }
    return false;
  }

  async release() {
    if (!this.held) {
      return;
    }
    this.held = false;
    process.off("exit", this.onExit);
    if ((await this.holder())?.pid === this.pid) {
      await rm(this.path, { force: true });
    }
  }

  // For process exit, where nothing asynchronous runs.
  releaseSync() {
    if (!this.held) {
      return;
    }
    this.held = false;
    try {
      if (JSON.parse(readFileSync(this.path, "utf8")).pid === this.pid) {
        rmSync(this.path, { force: true });
      }
    } catch {
      // gone already
    }
  }
}

function alive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) {
    return false;
  }
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === "EPERM";
  }
}

// What today's calls cost (local day), from the call log every relay on this
// machine writes to: the spend cap holds across programs and restarts.
export async function spentToday(logFile, now = new Date()) {
  let text;
  try {
    text = await readFile(logFile, "utf8");
  } catch {
    return 0;
  }
  const today = now.toDateString();
  let spent = 0;
  for (const line of text.split("\n")) {
    if (!line.includes('"answered"')) {
      continue;
    }
    try {
      const entry = JSON.parse(line);
      if (entry.event === "answered" && new Date(entry.at).toDateString() === today) {
        spent += Number(entry.cost_usd) || 0;
      }
    } catch {
      // a line cut short by a crash
    }
  }
  return spent;
}
