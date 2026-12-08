import type { Metadata } from "next";
import { Suspense } from "react";
import { SettingsShell } from "@/components/settings/settings-shell";
import { requireAdminPage } from "@/lib/require-admin-page";

export const metadata: Metadata = {
  title: "Settings — Ambient Studio",
};

async function AdminOnly() {
  await requireAdminPage("/");
  return <SettingsShell />;
}

export default function SettingsPage() {
  return (
    <Suspense fallback={<div className="min-h-dvh" />}>
      <AdminOnly />
    </Suspense>
  );
}
