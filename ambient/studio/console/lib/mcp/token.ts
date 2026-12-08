// Personal access tokens: what a member pastes into an MCP client. Only a
// SHA-256 of the token is stored, so the token itself is shown once, when made.

import { createHash, randomBytes } from "node:crypto";

export const TOKEN_PREFIX = "amb_";

export function newToken(): string {
  return `${TOKEN_PREFIX}${randomBytes(32).toString("base64url")}`;
}

export const hashToken = (token: string): string =>
  createHash("sha256").update(token).digest("hex");

// Enough of a token to recognise it in a list, e.g. "amb_3fK9…".
export const tokenHint = (token: string): string => `${token.slice(0, 8)}…`;

// The token from "Authorization: Bearer <token>", or null if there isn't one
// that looks like ours.
export function bearerToken(headers: Headers): string | null {
  const match = /^Bearer\s+(\S+)$/i.exec(headers.get("authorization") ?? "");
  const token = match?.[1] ?? "";
  return /^amb_[A-Za-z0-9_-]{20,100}$/.test(token) ? token : null;
}
