# @ambientintelligence/mcp

Ambient's video tools for your coding agent over MCP, with the model calls
Ambient makes for you running on **your own model key**, from your machine.

Make a token on the Studio's **Connect** page first.

## As a plugin (Claude Code, Codex)

The plugin adds two skills on top of the tools: **explore-videos** (find,
check and cite moments) and **annotate-dataset** (the manifest workflow, from
a first look at the data to a published layer). Each loads when a task needs
it.

**Claude Code** installs the tools too, and asks for your Studio address,
token and daily spend cap:

```bash
/plugin install ambient --marketplace ambient-intelligence-hq/ambient
```

It also adds a check that asks you before a full annotation run (which writes
a dataset's published layer) or a run with a budget over $2
(`AMBIENT_CONFIRM_OVER_USD`).

**Codex** installs the skills:

```bash
codex plugin marketplace add ambient-intelligence-hq/ambient
codex plugin add ambient@ambient
```

and the tools are added in `~/.codex/config.toml` (Codex plugins can't yet
start a local server):

```toml
[mcp_servers.ambient]
command = "npx"
args = ["-y", "@ambientintelligence/mcp", "--url", "https://<studio>"]
env_vars = ["AMBIENT_TOKEN"]
```

## As an MCP server only

```bash
claude mcp add ambient -- npx -y @ambientintelligence/mcp --url https://<studio> --token amb_…
```

## What it does

- **Forwards MCP** between your agent (stdio) and the Studio (`/api/mcp`) with
  your token. The tools are defined on the Studio and pass through unchanged.
- **Runs a relay.** When Ambient needs a model for you (a video question, an
  agent step in one of your jobs), the request comes here. This program checks
  it, adds your key, calls your provider and sends the answer back. It opens
  every connection itself; nothing on your machine accepts connections.
- **Keeps your key here.** The key goes in one place: the `Authorization`
  header of requests to the provider address in your settings. Studio and the
  engine never receive it, and an address inside a request is never used.

Before each call it checks that the request is a chat completion, that the
model is one you allow (`--models`), that your spend cap is not reached
(`--spend-cap`, counted over today on this computer from the call log), and
that your provider has not refused the key. Otherwise it answers *refused*
with the reason, and Ambient's run pauses until you fix it and resume it.

It reads the saved key again before each call: after `ambient-mcp login`, the
next call uses the new key, with no restart. When the provider refuses the key
itself (401, 402 out of credit, or 403 about the key or its limit), the relay
refuses later calls with that reason until a new key is saved.

**One relay per computer.** Every coding-agent session starts its own copy of
this program. The first one runs the relay for a Studio and token (it holds a
lock file next to the key); the others forward tools only, and one of them
takes over within 15 seconds when it exits. A program that exits stops asking
for calls and answers the ones it already has first. `ambient-mcp status`
shows which process runs the relay and what was spent today.

## Your key

Any of these, first found wins:

1. `AMBIENT_PROVIDER_KEY` (or `OPENROUTER_API_KEY`) in the environment.
2. `npx @ambientintelligence/mcp login`: OpenRouter sign-in in your browser. The approval
   page suggests a label (Ambient), a spending limit (`--login-limit`,
   default $5) and a 30-day expiry; you can change them there. The key is saved
   in `~/.config/ambient-mcp/key.json`, readable only by you.
3. The `connect_model_key` tool: listed while no key is connected, so your
   agent can start the same sign-in when a model is needed. It waits about two
   minutes for you to approve.

Without a key, the tools work and model calls stay on Ambient's side as they
would without this program.

`npx @ambientintelligence/mcp logout` forgets the saved key. A key made by sign-in stays
valid on OpenRouter until you delete it at https://openrouter.ai/settings/keys.

## Settings

| Flag | Environment | Default | |
|---|---|---|---|
| `--url` | `AMBIENT_URL` | | the Studio's address (https, or http on localhost) |
| `--token` | `AMBIENT_TOKEN` | | your personal access token |
| `--provider-url` | `AMBIENT_PROVIDER_URL` | `https://openrouter.ai/api/v1` | any OpenAI-compatible `/chat/completions` provider |
| `--models` | `AMBIENT_MODELS` | any | comma-separated; others are refused. The first is the model your video questions run on |
| `--spend-cap` | `AMBIENT_SPEND_CAP_USD` | none | refuse calls once this much is spent today on this computer, by every program (cost as the provider reports it) |
| `--parallel` | `AMBIENT_PARALLEL` | 4 | model calls at once |
| `--no-relay` | `AMBIENT_NO_RELAY=1` | | forward the tools only |
| `--login-limit` | `AMBIENT_LOGIN_LIMIT_USD` | 5 | the limit suggested on a new OpenRouter key |

`npx @ambientintelligence/mcp status` shows the settings and which key is in use (its last
four characters).

## Log

Every model call is a line in `~/.config/ambient-mcp/calls.jsonl`: time, model,
HTTP status, seconds, cost as the provider reported it, tokens in and out, and
request size. Prompts and answers are not logged. Progress goes to stderr,
which most agents show in their MCP logs.

## Requirements

Node 18.17 or later. No dependencies.

## Development

```bash
cd packages/mcp
npm test
node bin/ambient-mcp.mjs --url http://localhost:3000 --token amb_…
```
