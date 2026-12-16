import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { Suspense } from "react";
import { auth } from "@/app/(auth)/auth";
import { JobsPage } from "@/components/jobs/jobs-page";
import { jobsAllowed } from "@/lib/access";

export const metadata: Metadata = {
  title: "Jobs — Ambient Studio",
};

// For an admin who signed in as one (lib/access.ts, jobsAllowed): a run calls
// models on the server's account. The proxy sends anyone else to "/" first;
// the API route behind the page checks again.
async function AdminOnly() {
  const session = await auth();
  if (!jobsAllowed(session?.user?.role)) {
    redirect("/");
  }
  return <JobsPage />;
}

export default function Page() {
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <AdminOnly />
    </Suspense>
  );
}
