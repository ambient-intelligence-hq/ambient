import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { decide } from "../claude-hooks/confirm-spend.mjs";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const TOOL = (name) => `mcp__plugin_ambient_ambient__${name}`;

test("a full run asks first; a small trial goes through", () => {
  const full = decide({ tool_input: { budget_usd: 1, kind: "full", recipe: "r" }, tool_name: TOOL("run_manifest") });
  assert.equal(full.hookSpecificOutput.permissionDecision, "ask");
  assert.match(full.hookSpecificOutput.permissionDecisionReason, /published annotation layer/);
  assert.equal(decide({ tool_input: { budget_usd: 0.5, kind: "trial" }, tool_name: TOOL("run_manifest") }), null);
});

test("a budget over the limit asks, whatever starts the spending", () => {
  const big = decide({ tool_input: { budget_usd: 12, kind: "trial" }, tool_name: TOOL("run_manifest") }, 2);
  assert.match(big.hookSpecificOutput.permissionDecisionReason, /\$12\.00, over the \$2\.00/);
  assert.ok(decide({ tool_input: { budget_usd: 5 }, tool_name: TOOL("retry_job") }, 2));
  assert.ok(decide({ tool_input: { action: "resume", budget_usd: 5 }, tool_name: TOOL("control_job") }, 2));
  // Pausing or cancelling spends nothing.
  assert.equal(decide({ tool_input: { action: "pause", budget_usd: 5 }, tool_name: TOOL("control_job") }, 2), null);
  assert.equal(decide({ tool_input: { budget_usd: 5 }, tool_name: TOOL("retry_job") }, 10), null);
});

test("the hook runs as Claude Code calls it: JSON in, a decision or nothing out", () => {
  const run = (input, env = {}) =>
    spawnSync(process.execPath, [join(ROOT, "claude-hooks", "confirm-spend.mjs")], {
      encoding: "utf8",
      env: { ...process.env, ...env },
      input,
    });
  const asked = run(JSON.stringify({ tool_input: { kind: "full" }, tool_name: TOOL("run_manifest") }));
  assert.equal(asked.status, 0);
  assert.equal(JSON.parse(asked.stdout).hookSpecificOutput.permissionDecision, "ask");
  const quiet = run(JSON.stringify({ tool_input: { budget_usd: 3 }, tool_name: TOOL("retry_job") }), {
    AMBIENT_CONFIRM_OVER_USD: "5",
  });
  assert.equal(quiet.status, 0);
  assert.equal(quiet.stdout, "");
  const junk = run("not json");
  assert.equal(junk.status, 0);
  assert.equal(junk.stdout, "");
});

test("both manifests name the same plugin and version as the package", () => {
  const pkg = JSON.parse(readFileSync(join(ROOT, "package.json"), "utf8"));
  const claude = JSON.parse(readFileSync(join(ROOT, ".claude-plugin", "plugin.json"), "utf8"));
  const codex = JSON.parse(readFileSync(join(ROOT, "plugin.json"), "utf8"));
  assert.deepEqual([claude.name, codex.name], ["ambient", "ambient"]);
  assert.deepEqual([claude.version, codex.version], [pkg.version, pkg.version]);
  // The hook matches the tools of the server this plugin starts.
  const hooks = JSON.parse(readFileSync(join(ROOT, "claude-hooks", "hooks.json"), "utf8"));
  const server = Object.keys(claude.mcpServers)[0];
  assert.match(hooks.hooks.PreToolUse[0].matcher, new RegExp(`^mcp__plugin_${claude.name}_${server}__`));
});
