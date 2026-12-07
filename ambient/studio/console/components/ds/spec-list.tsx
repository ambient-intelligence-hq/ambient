import { cn } from "@/lib/utils";

// Mono key/value rows split by hairlines: recipes, review totals, metadata.
export function SpecList({
  items,
  className,
}: {
  items: { k: string; v: React.ReactNode }[];
  className?: string;
}) {
  return (
    <dl className={cn("grid", className)}>
      {items.map(({ k, v }) => (
        <div
          className="flex justify-between gap-4 border-line border-t py-2 font-ds-mono text-[11.5px]"
          key={k}
        >
          <dt className="text-muted-foreground uppercase tracking-[0.08em]">{k}</dt>
          <dd className="text-right text-text-secondary">{v}</dd>
        </div>
      ))}
    </dl>
  );
}
