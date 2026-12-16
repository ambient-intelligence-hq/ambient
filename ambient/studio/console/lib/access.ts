// How people get into the Studio, and what they may do there. Everything here
// reads the environment at call time, so one image serves every kind of install,
// and nothing imports the database, so the proxy can use it too.
//
//   STUDIO_ACCESS unset   "open"    every visitor gets a guest session. For a
//                                   local or private install.
//   STUDIO_ACCESS=closed  "closed"  one admin account (STUDIO_ADMIN_EMAIL /
//                                   STUDIO_ADMIN_PASSWORD); no guests or sign-ups.
//   STUDIO_ACCESS=github  "github"  sign in with GitHub only; no guests and no
//                                   passwords. Members can search and ask;
//                                   admins (STUDIO_ADMIN_GITHUB_LOGINS) also
//                                   manage collections, imports and agents.

export type AccessMode = "open" | "closed" | "github";
export type Role = "admin" | "member";

export function accessMode(): AccessMode {
  const value = process.env.STUDIO_ACCESS;
  return value === "closed" || value === "github" ? value : "open";
}

function envList(name: string): Set<string> {
  return new Set(
    (process.env[name] ?? "")
      .split(",")
      .map((item) => item.trim().toLowerCase())
      .filter(Boolean)
  );
}

function isAdminLogin(login: string): boolean {
  return envList("STUDIO_ADMIN_GITHUB_LOGINS").has(login.toLowerCase());
}

// STUDIO_GITHUB_ALLOWLIST limits who may sign in (comma-separated logins).
// Unset means any GitHub account. Admins are always allowed.
export function isGithubLoginAllowed(login: string): boolean {
  const allowed = envList("STUDIO_GITHUB_ALLOWLIST");
  if (allowed.size === 0) {
    return true;
  }
  return allowed.has(login.toLowerCase()) || isAdminLogin(login);
}

// Open and closed installs have a single trust level, as before: whoever is let
// in runs the install. Only GitHub sign-in separates members from admins.
export function roleFor(githubLogin?: string | null): Role {
  if (accessMode() !== "github") {
    return "admin";
  }
  return githubLogin && isAdminLogin(githubLogin) ? "admin" : "member";
}

export function isGithubConfigured(): boolean {
  return Boolean(process.env.AUTH_GITHUB_ID && process.env.AUTH_GITHUB_SECRET);
}

const DEFAULT_ENGINE_KEY = "dev-token";

// A production Studio must not talk to the engine with the built-in key.
export function engineKeyProblem(): string | null {
  if (process.env.NODE_ENV !== "production") {
    return null;
  }
  if (process.env.ALLOW_DEFAULT_API_KEY === "1") {
    return null;
  }
  const key = (process.env.ENGINE_API_KEY ?? "").trim();
  if (key && key !== DEFAULT_ENGINE_KEY) {
    return null;
  }
  return `ENGINE_API_KEY is unset or the default ("${DEFAULT_ENGINE_KEY}"). Set it to the engine's API_KEY, or set ALLOW_DEFAULT_API_KEY=1 for a private development stack.`;
}

// Pages only admins use, and where anyone else is sent instead.
const ADMIN_PAGES: [prefix: string, fallback: string][] = [
  ["/settings", "/"],
  ["/library/new", "/library"],
  ["/jobs", "/"],
];

const under = (pathname: string, prefix: string) =>
  pathname === prefix || pathname.startsWith(`${prefix}/`);

export function adminPageFallback(pathname: string): string | null {
  const hit = ADMIN_PAGES.find(([prefix]) => under(pathname, prefix));
  return hit ? hit[1] : null;
}

// Jobs spend on the server's model key, so they are for an admin who signed
// in as one: a GitHub admin, or the one account of a closed install. On an
// open install every guest is an admin (roleFor), so nobody gets jobs there.
export function jobsAllowed(role: Role | undefined | null): boolean {
  return role === "admin" && accessMode() !== "open";
}

// Where to send someone from a page they may not open, or null.
export function pageFallbackFor(
  pathname: string,
  role: Role | undefined | null
): string | null {
  const fallback = adminPageFallback(pathname);
  if (!fallback) {
    return null;
  }
  if (role !== "admin") {
    return fallback;
  }
  return under(pathname, "/jobs") && !jobsAllowed(role) ? fallback : null;
}

// STUDIO_PUBLIC_BROWSE=1, on a GitHub install, lets people who are not signed
// in browse and search public collections and play their videos. Asking the
// agent still needs sign-in. Off by default: every page needs sign-in.
export function visitorsAllowed(): boolean {
  return accessMode() === "github" && process.env.STUDIO_PUBLIC_BROWSE === "1";
}

// The pages a visitor may open: the library, a collection, search, and a
// results page someone was sent the link to.
// Not /library/new. Which API calls a visitor may make is decided in proxy.ts.
export function isVisitorPage(pathname: string): boolean {
  if (
    pathname === "/library" ||
    pathname === "/search" ||
    /^\/r\/[A-Za-z0-9_-]{16,32}$/.test(pathname)
  ) {
    return true;
  }
  // A collection, and the picture shown when its link is shared.
  const collection = /^\/library\/([^/]+)(\/opengraph-image[^/]*)?$/.exec(
    pathname
  );
  return collection !== null && collection[1] !== "new";
}

// Where to send someone after sign-in, from an untrusted `next` value. Only a
// path on this site is accepted, so a crafted link can't send them elsewhere.
export function safeNextPath(next: unknown): string {
  if (
    typeof next !== "string" ||
    !next.startsWith("/") ||
    next.startsWith("//") ||
    next.includes("\\") ||
    next.length > 2000
  ) {
    return "/";
  }
  return next;
}
