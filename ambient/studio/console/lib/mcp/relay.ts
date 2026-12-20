// The relay channel for a token's owner: how the local MCP program on their
// machine takes model requests from the engine and returns the answers, so
// that model calls for them run on their own key. The key never comes here.
//
// Each user has one relay, named by their user id, and reaches only that one:
// every call carries their member key (lib/ambient/engine-auth.ts), and the
// engine holds a member key to the relay with the member's own id
// (ambient/server/routes/relay.py).

import { engineFetch } from "@/lib/ambient/engine";
import { memberKeysOn } from "@/lib/ambient/engine-auth";

export const RELAY_ACTIONS = ["hello", "next", "answer", "status"] as const;
export type RelayAction = (typeof RELAY_ACTIONS)[number];

export const isRelayAction = (value: string): value is RelayAction =>
  (RELAY_ACTIONS as readonly string[]).includes(value);

// The longest a relay's request body may be: its details, or one provider
// answer. Provider answers are text, so this leaves plenty of room.
export const MAX_RELAY_BODY = 4_000_000;

// Relays work only when the engine can tell users apart.
export const relayAvailable = (): boolean => memberKeysOn();

export function relayFetch(
  userId: string,
  action: RelayAction,
  body?: string
): Promise<Response> {
  const path =
    action === "status"
      ? `/relay/${encodeURIComponent(userId)}`
      : `/relay/${encodeURIComponent(userId)}/${action}`;
  return engineFetch(
    action === "status" ? "GET" : "POST",
    path,
    body,
    { member: userId },
    userId,
    "mcp"
  );
}

// The user's relay when it is connected now, with the models it allows (the
// first is the one their sessions run on) and the provider it calls, as it
// reported them; null when it is not. Any failure counts as not connected.
export async function connectedRelay(
  userId: string
): Promise<{ models: string[]; provider?: string } | null> {
  if (!relayAvailable()) {
    return null;
  }
  try {
    const res = await relayFetch(userId, "status");
    if (!res.ok) {
      return null;
    }
    const status = (await res.json()) as {
      connected?: unknown;
      info?: { models?: unknown; provider_base_url?: unknown } | null;
    };
    if (status.connected !== true) {
      return null;
    }
    const models = Array.isArray(status.info?.models)
      ? status.info.models.filter(
          (m): m is string => typeof m === "string" && m !== ""
        )
      : [];
    const base = status.info?.provider_base_url;
    return typeof base === "string" && base
      ? { models, provider: base }
      : { models };
  } catch {
    return null;
  }
}
