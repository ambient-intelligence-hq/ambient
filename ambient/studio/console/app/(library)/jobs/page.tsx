import type { Metadata } from "next";
import { Suspense } from "react";
import { JobsPage } from "@/components/jobs/jobs-page";
import { requireAdminPage } from "@/lib/require-admin-page";

export const metadata: Metadata = {
  title: "Jobs — Ambient Studio",
};

// Admins only for now: a run calls models on the server's account. The proxy
// sends anyone else to "/" first; the API route behind the page checks again.
async function AdminOnly() {
  await requireAdminPage("/");
  return <JobsPage />;
}

export default function Page() {
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <AdminOnly />
    </Suspense>
  );
}
