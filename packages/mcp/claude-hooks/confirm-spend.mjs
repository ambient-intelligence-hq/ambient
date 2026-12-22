// Claude Code PreToolUse hook: asks the person before a job tool call that
// publishes a dataset's annotation layer or can spend more than a set amount.
// It only asks; budgets and spend caps are enforced by the engine and the relay.
//
// Reads the hook input on stdin, prints a permission decision on stdout, exits 0.
// Asks when:
//   run_manifest  kind "full" (writes the published layer), or budget_usd over the limit
//   retry_job     budget_usd over the limit
//   control_job   action "resume" with budget_usd over the limit
// The limit is AMBIENT_CONFIRM_OVER_USD (default 2).

import { pathToFileURL } from "node:url";

export function decide(input, limit = 2) {
  const name = String(input?.tool_name ?? "").split("__").pop();
  const args = input?.tool_input ?? {};
  const budget = Number(args.budget_usd);
  const over = Number.isFinite(budget) && budget > limit;
  const reasons = [];
  if (name === "run_manifest" && args.kind === "full") {
    reasons.push(
      "a full run writes the dataset's published annotation layer: start it only once the person has seen the trial's rows and agreed"
    );
  }
  if (over && (name !== "control_job" || args.action === "resume")) {
    reasons.push(`its budget is $${budget.toFixed(2)}, over the $${limit.toFixed(2)} that needs a yes`);
  }
  if (!reasons.length) {
    return null;
  }
  return {
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "ask",
      permissionDecisionReason: `Ambient ${name}: ${reasons.join("; ")}.`,
    },
  };
}

async function main() {
  let raw = "";
  for await (const chunk of process.stdin) {
    raw += chunk;
  }
  let input;
  try {
    input = JSON.parse(raw);
  } catch {
    return; // not ours to judge: let the call through to the usual permission check
  }
  const limit = Number(process.env.AMBIENT_CONFIRM_OVER_USD);
  const out = decide(input, Number.isFinite(limit) && limit >= 0 ? limit : 2);
  if (out) {
    process.stdout.write(JSON.stringify(out));
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await main();
}
