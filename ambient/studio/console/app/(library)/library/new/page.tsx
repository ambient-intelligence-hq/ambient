import type { Metadata } from "next";
import Link from "next/link";
import { ComingNext } from "@/components/library/coming-next";

export const metadata: Metadata = {
  title: "New collection — Ambient Studio",
};

export default function Page() {
  return (
    <ComingNext
      breadcrumb={<Link href="/library">Library</Link>}
      description="Pick where the videos come from, then how to index them."
      title="New collection"
      what="This form will pick a source (upload, YouTube, Hugging Face, S3 or R2, a server folder), set the index recipe and show the cost before anything runs."
    />
  );
}
