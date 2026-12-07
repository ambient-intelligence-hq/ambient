import type { Metadata } from "next";
import { Suspense } from "react";
import { CollectionPage } from "@/components/collection/collection-page";

export const metadata: Metadata = {
  title: "Collection — Ambient Studio",
};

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
