// Which key a call to the engine carries, for whom it is made. Server-only.
//
// This is the only code that reads the engine's keys. Every engine call goes
// through `engineAuthHeaders`, with the scope `engineScopeFor` (lib/auth-guard.ts)
// gives for the signed-in user:
//
//   undefined           an admin: the full key (ENGINE_API_KEY)
//   { member: userId }  a signed-in member: their member key, HMAC-SHA256 of
//                       their user id under MEMBER_KEY_SECRET, with the id in
//                       X-Ambient-Owner. The engine holds the call to that user
//                       and to public data, and refuses it (401) if the key and
//                       the id do not match. It can never run as an admin's.
//   "public"            no one in particular (a visitor): the read key
//                       (ENGINE_API_KEY_READ), else the full key narrowed with
//                       X-Ambient-Scope: public.
//
// Without MEMBER_KEY_SECRET (an engine from before member keys), a member's
// call goes as "public", as it did before.

import { createHmac } from "node:crypto";
import type { Role } from "@/lib/access";

export type MemberScope = { member: string };
export type EngineScope = "public" | MemberScope | undefined;

const fullKey = () => process.env.ENGINE_API_KEY || "dev-token";
const readKey = () => process.env.ENGINE_API_KEY_READ || "";
const memberSecret = () => (process.env.MEMBER_KEY_SECRET ?? "").trim();

// The engine's own rule for a user id (ambient/server/auth.py OWNER_ID).
const OWNER_ID = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

export const memberKeysOn = (): boolean => memberSecret() !== "";

export function memberKey(userId: string): string {
  const secret = memberSecret();
  if (!secret) {
    throw new Error("MEMBER_KEY_SECRET is not set, so there are no member keys");
  }
  return createHmac("sha256", secret).update(userId).digest("hex");
}

// The one place that turns the signed-in user into who the engine is told is
// asking: an admin gets the full key and sees everything; a member gets their
// own member key, so their calls are theirs and see public collections only; a
// guest is no one in particular and gets the public scope. (MCP callers are the
// owners of their tokens: lib/mcp/server.ts gives them { member: userId } too.)
export const engineScopeFor = (user: {
  id?: string | null;
  role: Role;
  type?: string;
}): EngineScope => {
  if (user.role === "admin") {
    return undefined;
  }
  if (user.type !== "guest" && user.id) {
    return { member: user.id };
  }
  return "public";
};

export const isMember = (scope: EngineScope): scope is MemberScope =>
  typeof scope === "object" && scope !== null && typeof scope.member === "string";

export function engineAuthHeaders(scope: EngineScope): Record<string, string> {
  if (scope === undefined) {
    return { "x-api-key": fullKey() };
  }
  if (isMember(scope) && memberKeysOn()) {
    if (!OWNER_ID.test(scope.member)) {
      // A user id the engine would refuse: fail here, never fall back to a
      // wider key.
      throw new Error("this user id cannot carry a member key");
    }
    return { "x-api-key": memberKey(scope.member), "x-ambient-owner": scope.member };
  }
  // A visitor, or a member while member keys are off.
  const read = readKey();
  return read
    ? { "x-api-key": read }
    : { "x-api-key": fullKey(), "x-ambient-scope": "public" };
}

// Problems with the member-key setting, for the start-up checks: it must be
// long enough and must not be one of the engine's keys.
export function memberKeyConfigError(): string | null {
  const secret = memberSecret();
  if (!secret) {
    return null;
  }
  if (secret.length < 32) {
    return "MEMBER_KEY_SECRET must be at least 32 characters (e.g. `openssl rand -hex 32`), the same value the engine has.";
  }
  if (secret === fullKey().trim() || secret === readKey().trim()) {
    return "MEMBER_KEY_SECRET must differ from ENGINE_API_KEY and ENGINE_API_KEY_READ.";
  }
  return null;
}
