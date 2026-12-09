import { NextResponse } from "next/server";
import { requireRole } from "@/lib/auth-guard";
import {
  createAccessToken,
  listAccessTokens,
  listAllAccessTokens,
} from "@/lib/db/queries";
import { mcpLimits } from "@/lib/mcp/limits";
import { hashToken, newToken, tokenHint } from "@/lib/mcp/token";
import { parseTokenName, TOKENS_PER_USER } from "@/lib/mcp/token-rules";

// GET /api/tokens: your access tokens (never the tokens themselves) and the
// limits each one has. ?all=1 lists everyone's, for admins.
export async function GET(request: Request) {
  const all = new URL(request.url).searchParams.get("all") === "1";
  const guard = await requireRole(all ? "admin" : "member");
  if (!guard.ok) {
    return guard.response;
  }
  return NextResponse.json({
    data: all
      ? await listAllAccessTokens()
      : await listAccessTokens(guard.user.id),
    limits: mcpLimits(),
  });
}

// POST /api/tokens {name}: make a token. The answer is the only time the token
// itself is shown; only its hash is kept.
export async function POST(request: Request) {
  const guard = await requireRole("member");
  if (!guard.ok) {
    return guard.response;
  }
  const parsed = parseTokenName(await request.json().catch(() => null));
  if (!parsed.ok) {
    return NextResponse.json({ error: parsed.error }, { status: 400 });
  }
  const mine = await listAccessTokens(guard.user.id);
  if (mine.length >= TOKENS_PER_USER) {
    return NextResponse.json(
      {
        error: `You can have ${TOKENS_PER_USER} tokens. Revoke one you no longer use first.`,
      },
      { status: 409 }
    );
  }
  const token = newToken();
  const row = await createAccessToken({
    hint: tokenHint(token),
    name: parsed.name,
    tokenHash: hashToken(token),
    userId: guard.user.id,
  });
  return NextResponse.json({ ...row, token }, { status: 201 });
}
