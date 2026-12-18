import { visitorsAllowed } from "./access";

// Where this Studio is reached from outside, without a trailing slash:
// STUDIO_PUBLIC_URL, else the sign-in URL. Empty when neither is set.
export function siteUrl(): string {
  const raw =
    process.env.STUDIO_PUBLIC_URL ||
    process.env.AUTH_URL ||
    process.env.NEXTAUTH_URL ||
    "";
  try {
    const u = new URL(raw);
    return `${u.origin}${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}`;
  } catch {
    return "";
  }
}

// Whether search engines should be told about this Studio's pages: only when
// people can open them without signing in, and the address is known.
export function isListed(): boolean {
  return visitorsAllowed() && siteUrl() !== "";
}

// What a crawler should be told. Pure, so it can be tested.
export function robotsRules(listed: boolean, site: string) {
  if (!listed) {
    return { rules: [{ disallow: "/", userAgent: "*" }] };
  }
  return {
    rules: [
      {
        allow: ["/library", "/search"],
        disallow: ["/api/", "/chat/", "/settings", "/library/new"],
        userAgent: "*",
      },
    ],
    sitemap: `${site}/sitemap.xml`,
  };
}

export function sitemapEntries(
  site: string,
  collections: { id: string; updated_at?: string | null }[]
) {
  return [
    { url: `${site}/library` },
    { url: `${site}/search` },
    ...collections.map((c) => ({
      lastModified: c.updated_at ? new Date(c.updated_at) : undefined,
      url: `${site}/library/${encodeURIComponent(c.id)}`,
    })),
  ];
}

// The address this Studio is reached at for a request: its public address when
// one is set, otherwise the one the request was sent to.
export function originFor(headers: Headers): string {
  const site = siteUrl();
  if (site) {
    return site;
  }
  const host =
    headers.get("x-forwarded-host") ?? headers.get("host") ?? "localhost:3000";
  const proto =
    headers.get("x-forwarded-proto") ??
    (host.startsWith("localhost") || host.startsWith("127.0.0.1")
      ? "http"
      : "https");
  return `${proto}://${host}${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}`;
}
