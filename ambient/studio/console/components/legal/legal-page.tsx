import Link from "next/link";
import type { ReactNode } from "react";
import { AmbientAvatar } from "@/components/chat/ambient-mark";
import { Eyebrow } from "@/components/ds";
import { LegalLinks } from "./legal-links";

// The frame for Terms, Privacy and Attributions: readable by anyone, signed
// in or not, so it has no app sidebar.
export function LegalPage({
  title,
  updated,
  children,
}: {
  title: string;
  updated?: string;
  children: ReactNode;
}) {
  return (
    <main className="min-h-dvh bg-sidebar">
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-8 px-4 pt-8 pb-16 md:px-10">
        <header className="flex items-center justify-between gap-4">
          <Link
            aria-label="Ambient Studio"
            className="flex items-center gap-2.5"
            href="/library"
          >
            <AmbientAvatar className="size-7 rounded-lg" />
            <span className="font-medium text-sm">Ambient</span>
          </Link>
          <LegalLinks />
        </header>
        <div className="flex flex-col gap-2">
          {updated ? <Eyebrow>Last updated {updated}</Eyebrow> : null}
          <h1 className="font-medium text-3xl tracking-[-0.02em]">{title}</h1>
        </div>
        <div className="flex flex-col gap-8">{children}</div>
      </div>
    </main>
  );
}

export function LegalSection({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-3 border-line border-t pt-6">
      <h2 className="font-medium text-lg tracking-[-0.015em]">{title}</h2>
      <div className="flex flex-col gap-3 text-sm text-text-secondary leading-relaxed [&_a]:text-brand-text [&_a]:hover:underline [&_li]:ml-5 [&_li]:list-disc [&_ul]:flex [&_ul]:flex-col [&_ul]:gap-1.5">
        {children}
      </div>
    </section>
  );
}

// How to reach the operator: takedown and abuse reports, and privacy requests.
export function Contact({
  contact,
  purpose,
}: {
  contact: string | null;
  purpose: string;
}) {
  if (!contact) {
    return (
      <p>
        No contact address has been set for this site. If you run it, set{" "}
        <code className="font-ds-mono text-[12px]">STUDIO_CONTACT_EMAIL</code>.
      </p>
    );
  }
  return (
    <p>
      {purpose} Write to <a href={`mailto:${contact}`}>{contact}</a>.
    </p>
  );
}
