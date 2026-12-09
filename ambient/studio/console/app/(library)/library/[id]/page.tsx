import type { Metadata } from "next";
import { Suspense } from "react";
import { CollectionPage } from "@/components/collection/collection-page";
import { getPublicCollection } from "@/lib/ambient/engine";

// A public collection's page says what it is, so a shared link shows its name
// and description. Anything else keeps the plain title.
export async function generateMetadata({
  params,
}: {
  params: Promise<{ id: string }>;
}): Promise<Metadata> {
  const { id } = await params;
  try {
    const c = await getPublicCollection(decodeURIComponent(id));
    const description =
      c.description || `${c.counts.files} videos to search and ask about.`;
    return {
      description,
      openGraph: { description, title: c.name, type: "website" },
      title: `${c.name} — Ambient Studio`,
    };
  } catch {
    return { title: "Collection — Ambient Studio" };
  }
}

// Filters and the open tab live in the URL; useSearchParams needs the Suspense.
export default async function Page({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <CollectionPage id={decodeURIComponent(id)} />
    </Suspense>
  );
}
