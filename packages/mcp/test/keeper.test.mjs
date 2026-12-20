import assert from "node:assert/strict";
import { test } from "node:test";
import { relayKeeper } from "../src/main.mjs";

// A program's relay slot, with a fake lock and relay: what the keeper does on each tick.
function slot({ held = true, free = false, key = "sk-1", relay = null } = {}) {
  const s = {
    lock: { held },
    relay,
    key,
    started: [],
    said: [],
    clock: 1_000_000,
  };
  s.tick = relayKeeper({
    lock: s.lock,
    takeLock: async () => {
      if (free) {
        s.lock.held = true;
      }
      return s.lock.held;
    },
    current: () => s.relay,
    startRelay: async (k) => {
      s.started.push(k);
      s.relay = { running: true, stopped: null };
    },
    reloadKey: async () => s.key,
    say: (line) => s.said.push(line),
    retryMs: 300_000,
    now: () => s.clock,
  });
  return s;
}

test("a relay Studio refused is tried again after a while, not at once", async () => {
  const refused = { running: false, stopped: "This Studio does not offer relays", stoppedAt: 1_000_000 };
  const s = slot({ relay: refused });
  await s.tick();
  assert.deepEqual(s.started, []);
  s.clock += 300_000;
  await s.tick();
  assert.deepEqual(s.started, ["sk-1"]);
  assert.match(s.said.at(-1), /trying the relay again/);
});

test("a program holding the lock with no key starts the relay once a key is saved", async () => {
  const s = slot({ key: null });
  await s.tick();
  assert.deepEqual(s.started, []);
  s.key = "sk-new";
  await s.tick();
  assert.deepEqual(s.started, ["sk-new"]);
  await s.tick(); // running: nothing more
  assert.equal(s.started.length, 1);
});

test("another program takes over once the holder has exited, and not before", async () => {
  const s = slot({ held: false });
  await s.tick();
  assert.deepEqual(s.started, []);
  const t = slot({ held: false, free: true });
  await t.tick();
  assert.deepEqual(t.started, ["sk-1"]);
  assert.match(t.said[0], /this one runs it now/);
});

test("a running relay is left alone", async () => {
  const s = slot({ relay: { running: true, stopped: null } });
  await s.tick();
  assert.deepEqual(s.started, []);
});
