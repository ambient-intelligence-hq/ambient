import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

function Tick({ className }: { className: string }) {
  return (
    <svg
      aria-hidden="true"
      className={cn("pointer-events-none absolute size-[11px] text-line-strong", className)}
      viewBox="0 0 11 11"
    >
      <path d="M5.5 0v11M0 5.5h11" stroke="currentColor" />
    </svg>
  );
}

// A hairline box with "+" marks on its corners, as on goambient.ai. Use it for
// the one important panel on a screen (a collection grid, a review panel).
export function CornerBox({
  ticks = "all",
  className,
  children,
  ...props
}: ComponentProps<"div"> & { ticks?: "all" | "top" }) {
  return (
    <div
      className={cn("relative border border-line bg-panel", className)}
      data-slot="corner-box"
      {...props}
    >
      <Tick className="-top-1.5 -left-1.5" />
      <Tick className="-top-1.5 -right-1.5" />
      {ticks === "all" ? (
        <>
          <Tick className="-bottom-1.5 -left-1.5" />
          <Tick className="-right-1.5 -bottom-1.5" />
        </>
      ) : null}
      {children}
    </div>
  );
}
