import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

// A small uppercase mono label: section headings, table headers, spec keys.
// `live` adds the orange dot for something running right now.
export function Eyebrow({
  live = false,
  className,
  children,
  ...props
}: ComponentProps<"span"> & { live?: boolean }) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-2 font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]",
        className
      )}
      data-slot="eyebrow"
      {...props}
    >
      {live ? (
        <span
          aria-hidden="true"
          className="size-1.5 rounded-full bg-brand shadow-[0_0_0_3px_var(--color-brand-soft)]"
        />
      ) : null}
      {children}
    </span>
  );
}
