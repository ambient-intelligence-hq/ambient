import {
  Binary,
  Braces,
  Brackets,
  Calendar,
  CircleDashed,
  Clock,
  Hash,
  ToggleLeft,
  Type,
} from "lucide-react";
import type { ValueKind } from "@/lib/tables/values";
import { cn } from "@/lib/utils";

const ICONS = {
  binary: Binary,
  boolean: ToggleLeft,
  date: Calendar,
  float: Hash,
  integer: Hash,
  list: Brackets,
  other: CircleDashed,
  struct: Braces,
  text: Type,
  time: Clock,
} as const;

// A small mark for what a column holds (number, text, list, ...), so a row of
// columns can be scanned without reading each type name.
export function KindIcon({
  kind,
  className,
}: {
  kind: ValueKind;
  className?: string;
}) {
  const Icon = ICONS[kind];
  return (
    <Icon
      aria-hidden="true"
      className={cn("size-3 shrink-0 text-muted-foreground", className)}
      strokeWidth={1.75}
    />
  );
}
