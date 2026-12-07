import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

// A grid of cells that share one hairline, instead of separate rounded cards.
// Children are the cells; `minCell` is the narrowest a cell may get.
export function CellGrid({
  minCell = 280,
  className,
  style,
  ...props
}: ComponentProps<"div"> & { minCell?: number }) {
  return (
    <div
      className={cn(
        "grid border-line border-t border-l [&>*]:min-w-0 [&>*]:border-line [&>*]:border-r [&>*]:border-b",
        className
      )}
      data-slot="cell-grid"
      style={{ gridTemplateColumns: `repeat(auto-fill, minmax(${minCell}px, 1fr))`, ...style }}
      {...props}
    />
  );
}

export function Cell({ className, ...props }: ComponentProps<"div">) {
  return <div className={cn("bg-panel p-5", className)} data-slot="cell" {...props} />;
}
