import type { Metadata } from "next";
import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { ConnectPage } from "@/components/connect/connect-page";
import { currentUser } from "@/lib/auth-guard";
import { mcpLimits } from "@/lib/mcp/limits";
import { TOOLS } from "@/lib/mcp/tools";
import { siteUrl } from "@/lib/site";

export const metadata: Metadata = {
  title: "Connect your agent — Ambient Studio",
};

// Where an agent reaches this Studio: its public address when one is set,
// otherwise the address this page was asked for.
async function endpoint(): Promise<string> {
  const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";
  const site = siteUrl();
  if (site) {
    return `${site}/api/mcp`;
  }
  const h = await headers();
  const host = h.get("x-forwarded-host") ?? h.get("host") ?? "localhost:3000";
  const proto =
    h.get("x-forwarded-proto") ??
    (host.startsWith("localhost") ? "http" : "https");
  return `${proto}://${host}${base}/api/mcp`;
}

// /connect: make an access token and point an AI agent (Claude Code, Cursor,
// any MCP client) at the video index.
export default async function Page() {
  const user = await currentUser();
  if (!user) {
    redirect("/login?next=/connect");
  }
  return (
    <ConnectPage
      endpoint={await endpoint()}
      isAdmin={user.role === "admin"}
      limits={mcpLimits()}
      tools={TOOLS.map((t) => ({ description: t.description, name: t.name }))}
    />
  );
}
