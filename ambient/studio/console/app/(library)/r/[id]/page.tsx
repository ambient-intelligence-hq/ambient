import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { connection } from "next/server";
import { Suspense } from "react";
import { ResultsPage } from "@/components/results/results-page";
import { currentUser } from "@/lib/auth-guard";
import { getResultPage } from "@/lib/db/queries";
import { parsePageId } from "@/lib/mcp/results";
import { engineScopeFor } from "@/lib/ambient/engine-auth";
import { frameKey } from "@/lib/results/frame-key";
import { mediaKeys } from "@/lib/results/media-key";
import { canOpen, parseVisibility } from "@/lib/results/visibility";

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
  const user = (await currentUser()) ?? null;
  const open = canOpen(row, user);
  // Someone the page is not shared with learns nothing about it, not even
  // that it exists.
  if (open === "no") {
    notFound();
  }
  if (open === "sign_in") {
    return (
      <div className="mx-auto flex w-full max-w-xl flex-col gap-4 px-4 pt-24 pb-16 md:px-10">
        <h1 className="font-medium text-2xl tracking-[-0.02em]">
          Sign in to open this page
        </h1>
        <p className="text-sm text-text-secondary leading-relaxed">
          If there is a results page at this link, it is not shared with
          everyone. Sign in to see whether it is shared with you.
        </p>
        <Link
          className="font-medium text-brand-text text-sm hover:underline"
          href={`/login?next=${encodeURIComponent(`/r/${row.id}`)}`}
        >
          Sign in
        </Link>
      </div>
    );
  }
  const visibility = parseVisibility(row.visibility) ?? "private";
  const secret = process.env.AUTH_SECRET ?? "";
  return (
    <ResultsPage
      content={row.content}
      // The frame is asked for without the viewer's sign-in, so it gets a
      // short-lived key from here, where the viewer was checked.
      frameKey={row.content.page ? frameKey(row.id, secret) : undefined}
      // So are its videos and stills: one key per video on the page, opening
      // only that video, with no more than this viewer could see signed in.
      mediaKeys={
        row.content.page
          ? mediaKeys(
              row.content.groups.flatMap((g) => g.moments.map((m) => m.videoId)),
              user ? engineScopeFor(user) : "public",
              secret
            )
          : undefined
      }
      isOwner={user?.id === row.userId}
      pageId={row.id}
      title={row.title}
      updatedAt={row.updatedAt.toISOString()}
      visibility={visibility}
    />
  );
}
