import type { Metadata } from "next";
import Link from "next/link";
import { ComingNext } from "@/components/library/coming-next";

export const metadata: Metadata = {
  title: "Collection — Ambient Studio",
};

export default function Page() {
  return (
    <ComingNext
      breadcrumb={<Link href="/library">Library</Link>}
      title="Collection"
      what="This page will show indexing progress, every video with its stage status and errors, retry for failures, and the collection's recipe."
    />
  );
}
