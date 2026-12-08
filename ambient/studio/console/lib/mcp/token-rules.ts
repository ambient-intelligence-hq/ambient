// What a token's name may be and how many tokens one person may have. No
// Node APIs here, so the browser can use it too (lib/mcp/token.ts cannot be).
export const TOKENS_PER_USER = 10;
export const TOKEN_NAME_MAX = 80;

export function parseTokenName(
  body: unknown
): { name: string; ok: true } | { error: string; ok: false } {
  const raw = (body as { name?: unknown } | null)?.name;
  const name = typeof raw === "string" ? raw.trim() : "";
  if (!name) {
    return { error: "Give the token a name.", ok: false };
  }
  if (name.length > TOKEN_NAME_MAX) {
    return {
      error: `The name is too long (at most ${TOKEN_NAME_MAX} characters).`,
      ok: false,
    };
  }
  return { name, ok: true };
}
