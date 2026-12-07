import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

// A mono chip for metadata and recipe facts ("tempora", "2 cameras").
// `dashed` marks something weaker, e.g. a claim resting on a caption only.
export function Chip({
  dashed = false,
  className,
  ...props
}: ComponentProps<"span"> & { dashed?: boolean }) {
  return (
    <span
      className={cn(
        "inline-flex h-6 items-center gap-1.5 whitespace-nowrap rounded-sm border border-line-strong px-2 font-ds-mono text-[11px] text-text-secondary",
        dashed ? "border-dashed" : "bg-panel",
        className
      )}
      data-slot="chip"
      {...props}
    />
  );
}
