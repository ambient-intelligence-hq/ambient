import type { Metadata } from "next";
import { Suspense } from "react";
import { NewCollectionPage } from "@/components/new-collection/new-collection-page";
import { requireAdminPage } from "@/lib/require-admin-page";

export const metadata: Metadata = {
  title: "New collection — Ambient Studio",
};

// ?collection=<id> turns this into "Add videos" for an existing collection.
async function AdminOnly() {
  await requireAdminPage("/library");
  return <NewCollectionPage />;
}

export default function Page() {
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <AdminOnly />
    </Suspense>
  );
}
