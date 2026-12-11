import type { Role } from "@/lib/access";

// Which role each engine index route needs when called through
// /api/ambient/index/<path> (the route file holds the list of paths that are
// let through at all).

const ID = "[A-Za-z0-9_.:-]+";

// What a member may call: reading collections and videos, and searching.
// Everything else that is let through (creating and editing collections,
// imports and their estimates, re-indexing) changes the library or spends
// money, so it needs an admin.
const MEMBER_ROUTES: Record<string, RegExp[]> = {
  GET: [
    /^index\/capabilities$/,
    /^collections$/,
    new RegExp(`^collections/${ID}$`),
    new RegExp(`^collections/${ID}/videos$`),
    new RegExp(`^collections/${ID}/tables/files$`),
    new RegExp(`^collections/${ID}/tables/files/${ID}$`),
    /^moments$/,
    new RegExp(`^files/${ID}/segments$`),
    new RegExp(`^files/${ID}/transcript$`),
  ],
  POST: [/^search$/],
};

export function roleNeeded(method: string, path: string): Role {
  // HEAD is GET without the body (DuckDB asks a table file's size that way).
  const routes = MEMBER_ROUTES[method === "HEAD" ? "GET" : method] ?? [];
  return routes.some((re) => re.test(path))
    ? "member"
    : "admin";
}
