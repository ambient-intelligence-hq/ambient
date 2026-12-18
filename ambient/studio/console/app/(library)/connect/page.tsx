import type { Metadata } from "next";
import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { ConnectPage } from "@/components/connect/connect-page";
import { currentUser } from "@/lib/auth-guard";
import { mcpLimits } from "@/lib/mcp/limits";
import { TOOLS } from "@/lib/mcp/tools";
import { originFor } from "@/lib/site";

export const metadata: Metadata = {
  title: "Connect your agent — Ambient Studio",
};

// /connect: make an access token and point an AI agent (Claude Code, Cursor,
// any MCP client) at the video index.
export default async function Page() {
  const user = await currentUser();
  if (!user) {
    redirect("/login?next=/connect");
  }
  return (
    <ConnectPage
      endpoint={`${originFor(await headers())}/api/mcp`}
      isAdmin={user.role === "admin"}
      limits={mcpLimits()}
      tools={TOOLS.map((t) => ({ description: t.description, name: t.name }))}
    />
  );
}
