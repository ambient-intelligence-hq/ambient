import type { MetadataRoute } from "next";
import { listPublicCollections } from "@/lib/ambient/engine";
import { isListed, sitemapEntries, siteUrl } from "@/lib/site";

export const dynamic = "force-dynamic";

// The pages a visitor can open: the library, search, and each public
// collection. Empty when this Studio needs sign-in.
export default async function sitemap(): Promise<MetadataRoute.Sitemap> {
  if (!isListed()) {
    return [];
  }
  try {
    const { data } = await listPublicCollections();
    return sitemapEntries(siteUrl(), data);
  } catch {
    return sitemapEntries(siteUrl(), []);
  }
}
