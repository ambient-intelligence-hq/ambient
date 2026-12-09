import Link from "next/link";
import { LEGAL_PAGES } from "@/lib/legal";
import { cn } from "@/lib/utils";

// "Terms · Privacy · Attributions": the links every page carries.
export function LegalLinks({ className }: { className?: string }) {
  return (
    <nav
      aria-label="Legal"
      className={cn(
        "flex flex-wrap gap-x-3 gap-y-1 font-ds-mono text-[11px] text-text-faint",
        className
      )}
    >
      {LEGAL_PAGES.map((p) => (
        <Link
          className="hover:text-foreground hover:underline"
          href={p.href}
          key={p.href}
        >
          {p.label}
        </Link>
      ))}
    </nav>
  );
}
