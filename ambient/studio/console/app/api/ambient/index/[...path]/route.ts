import { type NextRequest, NextResponse } from "next/server";
import { engineFetch } from "@/lib/ambient/engine";
import { roleNeeded } from "@/lib/ambient/index-access";
import { clientIp, isLimited, quotaSubject } from "@/lib/quota";
import { takeQuota } from "@/lib/quota-server";
import { engineScopeFor } from "@/lib/ambient/engine-auth";
import { requireRole, requireViewer } from "@/lib/auth-guard";

// /api/ambient/index/<engine path> — the browser's way to the engine's video-index
// routes (collections, imports, search, moments) without seeing the engine key.
// Only the routes the Studio uses are let through; anything else is a 404, so this
// is not a general engine proxy. Deleting collections is deliberately not exposed.
//
//   /api/ambient/index/collections/col_1/videos?q=21297  ->  GET /v1/collections/col_1/videos?q=21297

const ID = "[A-Za-z0-9_.:-]+";
const ROUTES: Record<string, RegExp[]> = {
  GET: [
    /^index\/capabilities$/,
    /^collections$/,
    new RegExp(`^collections/${ID}$`),
    new RegExp(`^collections/${ID}/videos$`),
    // The Parquet files themselves have a route of their own (ranged bytes).
    new RegExp(`^collections/${ID}/tables/files$`),
    /^imports$/,
    new RegExp(`^imports/${ID}$`),
    /^moments$/,
    new RegExp(`^files/${ID}/segments$`),
    new RegExp(`^files/${ID}/transcript$`),
  ],
  PATCH: [new RegExp(`^collections/${ID}$`)],
  POST: [
    /^collections$/,
    new RegExp(`^collections/${ID}/reindex$`),
    new RegExp(`^collections/${ID}/tables/rebuild$`),
    /^imports$/,
    /^imports\/estimate$/,
    new RegExp(`^imports/${ID}/cancel$`),
    /^search$/,
  ],
};

async function forward(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> }
) {
  const { path } = await params;
  const joined = path.join("/");
  // Read routes are open to members and, where allowed, visitors; the rest
  // need an admin.
  let scope: ReturnType<typeof engineScopeFor>;
  let refundSearch: (() => Promise<void>) | null = null;
  let actorId: string | undefined;
  if (roleNeeded(request.method, joined) === "admin") {
    const guard = await requireRole("admin");
    if (!guard.ok) {
      return guard.response;
    }
    scope = engineScopeFor(guard.user);
    actorId = guard.user.id;
  } else {
    const viewer = await requireViewer();
    if (!viewer.ok) {
      return viewer.response;
    }
    scope = viewer.scope;
    actorId = viewer.user?.id;
    // Each search embeds its query, which costs money: limit how many a
    // member or a visitor (by address) may run.
    if (joined === "search" && isLimited(viewer.user?.role)) {
      const taken = await takeQuota(
        "search",
        quotaSubject(viewer.user?.id, clientIp(request.headers))
      );
      if (!taken.ok) {
        return NextResponse.json(
          { error: taken.message },
          {
            headers: { "retry-after": String(taken.retryAfter) },
            status: 429,
          }
        );
      }
      refundSearch = taken.refund;
    }
  }
  const allowed = (ROUTES[request.method] ?? []).some((re) => re.test(joined));
  if (!allowed) {
    return NextResponse.json({ error: "not found" }, { status: 404 });
  }
  const body =
    request.method === "GET" ? undefined : (await request.text()) || undefined;
  try {
    const upstream = await engineFetch(
      request.method,
      `/${joined}${request.nextUrl.search}`,
      body,
      scope,
      actorId
    );
    const text = await upstream.text();
    return new Response(text, {
      headers: {
        "content-type":
          upstream.headers.get("content-type") ?? "application/json",
      },
      status: upstream.status,
    });
  } catch (e) {
    await refundSearch?.();
    return NextResponse.json(
      { error: `engine unreachable: ${(e as Error).message}` },
      { status: 502 }
    );
  }
}

export { forward as GET, forward as PATCH, forward as POST };
