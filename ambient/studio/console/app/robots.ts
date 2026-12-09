import type { MetadataRoute } from "next";
import { isListed, robotsRules, siteUrl } from "@/lib/site";

export const dynamic = "force-dynamic";

export default function robots(): MetadataRoute.Robots {
  return robotsRules(isListed(), siteUrl());
}
