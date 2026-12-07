import type { Metadata } from "next";
import { LibraryPage } from "@/components/library/library-page";

export const metadata: Metadata = {
  title: "Library — Ambient Studio",
};

export default function Page() {
  return <LibraryPage />;
}
