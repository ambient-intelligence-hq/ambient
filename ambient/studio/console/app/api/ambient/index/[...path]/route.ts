import { type NextRequest, NextResponse } from "next/server";
import { auth } from "@/app/(auth)/auth";
import { engineFetch } from "@/lib/ambient/engine";
import { isClosedAccess } from "@/lib/constants";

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
    /^imports$/,
    /^imports\/estimate$/,
    new RegExp(`^imports/${ID}/cancel$`),
    /^search$/,
  ],
};

async function isSignedIn() {
  const session = await auth();
  if (!session?.user) {
    return false;
  }
  return !(isClosedAccess() && session.user.type === "guest");
}

async function forward(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> }
) {
  if (!(await isSignedIn())) {
    return NextResponse.json({ error: "unauthorized" }, { status: 401 });
  }
  const { path } = await params;
  const joined = path.join("/");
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
      body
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
    return NextResponse.json(
      { error: `engine unreachable: ${(e as Error).message}` },
      { status: 502 }
    );
  }
}

export { forward as GET, forward as PATCH, forward as POST };
