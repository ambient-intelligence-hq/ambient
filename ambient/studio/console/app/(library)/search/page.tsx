import type { Metadata } from "next";
import { Suspense } from "react";
import { SearchPage } from "@/components/search/search-page";

export const metadata: Metadata = {
  title: "Search — Ambient Studio",
};

// The query, collection and filters live in the URL, so a search can be
// reloaded or shared. useSearchParams needs the Suspense boundary.
export default function Page() {
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <SearchPage />
    </Suspense>
  );
}
