import { type NextRequest, NextResponse } from "next/server";
import { getToken } from "next-auth/jwt";
import {
  accessMode,
  isVisitorPage,
  pageFallbackFor,
  roleFor,
  visitorsAllowed,
} from "./lib/access";
import { roleNeeded } from "./lib/ambient/index-access";
import { guestRegex, isClosedAccess, isSecureRequest } from "./lib/constants";
import { isLegalPage } from "./lib/legal";

export async function proxy(request: NextRequest) {
  const { pathname } = request.nextUrl;

  if (pathname.startsWith("/ping")) {
    return new Response("pong", { status: 200 });
  }

  if (pathname.startsWith("/api/auth")) {
    return NextResponse.next();
  }

  // AI agents come with an access token, not a sign-in cookie; the route
  // checks it (lib/mcp/server.ts). The relay routes are the same: the local
  // MCP program calls them with the token.
  if (pathname === "/api/mcp" || pathname.startsWith("/api/relay/")) {
    return NextResponse.next();
  }

  // The sealed frame of a results page is asked for without the viewer's
  // sign-in; the route checks the key the page gave it (lib/results).
  if (request.method === "GET" && RESULT_FRAME.test(pathname)) {
    return NextResponse.next();
  }
  // So is the frame's video and its stills: a request that carries a key goes
  // to the route, which checks it is a valid key for that very video
  // (lib/results/media-key.ts) and otherwise asks for sign-in as usual.
  if (
    request.method === "GET" &&
    FILE_CONTENT.test(pathname) &&
    request.nextUrl.searchParams.has("k")
  ) {
    return NextResponse.next();
  }

  // Terms, privacy and attributions can be read by anyone, signed in or not.
  if (request.method === "GET" && isLegalPage(pathname)) {
    return NextResponse.next();
  }

  const token = await getToken({
    req: request,
    secret: process.env.AUTH_SECRET,
    secureCookie: isSecureRequest(request),
  });

  const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

  // A guest cookie from before the install was closed doesn't count as signed in.
  if (isClosedAccess() && (!token || guestRegex.test(token.email ?? ""))) {
    if (pathname === "/login") {
      return NextResponse.next();
    }
    if (visitorsAllowed()) {
      if (isVisitorRequest(request.method, pathname)) {
        return NextResponse.next();
      }
      // The home page is the chat, which needs sign-in. A visitor who just
      // arrives gets the library; one who came to ask something signs in.
      if (pathname === "/" && !request.nextUrl.search) {
        return NextResponse.redirect(new URL(`${base}/library`, request.url));
      }
    }
    if (pathname.startsWith("/api/")) {
      return NextResponse.json({ error: "unauthorized" }, { status: 401 });
    }
    const login = new URL(`${base}/login`, request.url);
    // GitHub sign-in comes back to the page that was asked for.
    const asked = `${pathname}${request.nextUrl.search}`;
    if (accessMode() === "github" && asked !== "/") {
      login.searchParams.set("next", asked);
    }
    return NextResponse.redirect(login);
  }

  if (!token) {
    const redirectUrl = encodeURIComponent(new URL(request.url).pathname);

    return NextResponse.redirect(
      new URL(`${base}/api/auth/guest?redirectUrl=${redirectUrl}`, request.url)
    );
  }

  const isGuest = guestRegex.test(token?.email ?? "");

  if (token && !isGuest && ["/login", "/register"].includes(pathname)) {
    return NextResponse.redirect(new URL(`${base}/`, request.url));
  }

  // Admin-only pages get a real redirect here. The pages check the role again,
  // but from inside a streamed render, where a redirect arrives as a 200.
  const fallback = pageFallbackFor(
    pathname,
    roleFor(token.githubLogin as string | undefined)
  );
  if (fallback) {
    return NextResponse.redirect(new URL(`${base}${fallback}`, request.url));
  }

  return NextResponse.next();
}

// What someone who is not signed in may request when visitors are allowed:
// the visitor pages, and the read-only calls those pages make. The routes
// behind them ask the engine for public collections only.
const RESULT_FRAME = /^\/r\/[A-Za-z0-9_-]{16,32}\/frame$/;
const INDEX_API = "/api/ambient/index/";
// A video's bytes and its still images.
const FILE_CONTENT = /^\/api\/ambient\/files\/[^/]+\/(content|thumbnail)$/;
// How many people said what on a results page (no names).
const PAGE_FEEDBACK = /^\/api\/results\/[A-Za-z0-9_-]{16,32}\/feedback$/;

function isVisitorRequest(method: string, pathname: string): boolean {
  if (
    method === "GET" &&
    (isVisitorPage(pathname) ||
      FILE_CONTENT.test(pathname) ||
      PAGE_FEEDBACK.test(pathname) ||
      pathname === "/api/quota")
  ) {
    return true;
  }
  if (pathname.startsWith(INDEX_API)) {
    return roleNeeded(method, pathname.slice(INDEX_API.length)) === "member";
  }
  return false;
}

export const config = {
  // `api/ambient/files$` (the video upload) is left out on purpose: a matched
  // request's body is buffered in memory and truncated at 10MB before the route
  // sees it. That route checks sign-in itself. Its subpaths stay matched.
  // The favicon and brand mark are public: the login page shows them signed out.
  matcher: [
    "/",
    "/chat/:id",
    "/login",
    "/register",

    "/((?!_next/static|_next/image|icon.png|ambient-mark.jpg|sitemap.xml|robots.txt|api/ambient/files$).*)",
  ],
};
