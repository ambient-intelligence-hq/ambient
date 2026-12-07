import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

// Coloured state pills from the mockups: green done, blue running, orange
// needs attention, grey idle. Light and dark shades both keep 4.5:1 contrast.
const TONES = {
  info: "bg-blue-50 text-blue-700 dark:bg-blue-500/15 dark:text-blue-300",
  neutral: "bg-muted text-muted-foreground",
  success:
    "bg-emerald-50 text-emerald-800 dark:bg-emerald-500/15 dark:text-emerald-300",
  warning:
    "bg-orange-50 text-orange-800 dark:bg-orange-500/15 dark:text-orange-300",
} as const;

export type PillTone = keyof typeof TONES;

export function StatusPill({
  tone,
  children,
  className,
}: {
  tone: PillTone;
  children: ReactNode;
  className?: string;
}) {
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 font-medium text-xs [&_svg]:size-3",
        TONES[tone],
        className
      )}
    >
      {children}
    </span>
  );
}
