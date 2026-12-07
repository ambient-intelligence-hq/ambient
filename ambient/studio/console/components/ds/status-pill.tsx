import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

const TONES = {
  bad: { dot: "bg-bad", text: "text-bad" },
  good: { dot: "bg-good", text: "text-good" },
  live: { dot: "bg-brand shadow-[0_0_0_3px_var(--color-brand-soft)]", text: "text-brand-text" },
  neutral: { dot: "bg-text-faint", text: "text-muted-foreground" },
} as const;

export type StatusTone = keyof typeof TONES;

// State as a mono pill with a dot: good (done), live (running), bad (failed),
// neutral (idle or queued). Colour is never the only signal: the words say it.
export function StatusPill({
  tone,
  className,
  children,
  ...props
}: ComponentProps<"span"> & { tone: StatusTone }) {
  return (
    <span
      className={cn(
        "inline-flex h-6 items-center gap-1.5 whitespace-nowrap rounded-sm border border-line-strong px-2 font-ds-mono text-[11px] uppercase tracking-[0.04em]",
        TONES[tone].text,
        className
      )}
      data-slot="status-pill"
      {...props}
    >
      <span aria-hidden="true" className={cn("size-1.5 rounded-full", TONES[tone].dot)} />
      {children}
    </span>
  );
}
