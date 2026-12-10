import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { connection } from "next/server";
import { Suspense } from "react";
import { ResultsPage } from "@/components/results/results-page";
import { getResultPage } from "@/lib/db/queries";
import { parsePageId } from "@/lib/mcp/results";

// Opened by link only: kept out of search engines.
export const metadata: Metadata = {
  robots: { follow: false, index: false },
  title: "Results — Ambient Studio",
};

// /r/<id>: a page of moments an agent saved with share_results.
export default function Page({ params }: { params: Promise<{ id: string }> }) {
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <Body params={params} />
    </Suspense>
  );
}

async function Body({ params }: { params: Promise<{ id: string }> }) {
  await connection();
  const id = parsePageId((await params).id);
  const row = id ? await getResultPage(id) : null;
  if (!row) {
    notFound();
  }
  return (
    <ResultsPage
      content={row.content}
      pageId={row.id}
      title={row.title}
      updatedAt={row.updatedAt.toISOString()}
    />
  );
}
