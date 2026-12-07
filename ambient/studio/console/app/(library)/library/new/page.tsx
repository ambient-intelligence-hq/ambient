import type { Metadata } from "next";
import { Suspense } from "react";
import { NewCollectionPage } from "@/components/new-collection/new-collection-page";

export const metadata: Metadata = {
  title: "New collection — Ambient Studio",
};

// ?collection=<id> turns this into "Add videos" for an existing collection.
export default function Page() {
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <NewCollectionPage />
    </Suspense>
  );
}
