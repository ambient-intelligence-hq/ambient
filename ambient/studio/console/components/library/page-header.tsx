"use client";

import { PanelLeftIcon } from "lucide-react";
import type { ReactNode } from "react";
import { Eyebrow } from "@/components/ds";
import { Button } from "@/components/ui/button";
import { useSidebar } from "@/components/ui/sidebar";
import { cn } from "@/lib/utils";

// Top of a Library or Search page, as the design system draws it: a mono
// eyebrow (the breadcrumb, with a live dot while something runs), the title,
// a short lede, and the page's actions on the right (they wrap under on
// phones, where a sidebar button sits before the title).
export function PageHeader({
  title,
  description,
  breadcrumb,
  live = false,
  actions,
  className,
}: {
  title: string;
  description?: ReactNode;
  breadcrumb?: ReactNode;
  live?: boolean;
  actions?: ReactNode;
  className?: string;
}) {
  const { toggleSidebar } = useSidebar();
  return (
    <header
      className={cn("flex flex-wrap items-end gap-x-6 gap-y-4", className)}
    >
      <div className="min-w-0 flex-1 basis-80">
        {breadcrumb ? (
          <Eyebrow
            className="mb-3.5 max-w-full [&_a:hover]:text-foreground"
            live={live}
          >
            <span className="truncate">{breadcrumb}</span>
          </Eyebrow>
        ) : null}
        <div className="flex items-center gap-1">
          {/* Phones only: there the sidebar is a sheet with no other way in.
              On wider screens the sidebar has its own collapse control. */}
          <Button
            aria-label="Open sidebar"
            className="-ml-2 md:hidden"
            onClick={toggleSidebar}
            size="icon-sm"
            variant="ghost"
          >
            <PanelLeftIcon className="size-4" />
          </Button>
          <h1 className="font-medium text-[34px] leading-[1.08] tracking-[-0.035em]">
            {title}
          </h1>
        </div>
        {description ? (
          <p className="mt-2.5 max-w-xl text-[15px] text-muted-foreground">
            {description}
          </p>
        ) : null}
      </div>
      {actions ? (
        <div className="flex flex-wrap items-center gap-2">{actions}</div>
      ) : null}
    </header>
  );
}

// The search box shared by Library, Search and collection pages: a hairline
// field with the site's orange ">" prompt marker.
export function PromptField({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return (
    <span
      className={cn(
        "flex h-9 min-w-0 items-center gap-2 rounded-md border border-line-strong bg-panel px-3 focus-within:ring-[3px] focus-within:ring-ring/30",
        className
      )}
    >
      <span aria-hidden="true" className="font-ds-mono text-brand">
        &gt;
      </span>
      {children}
    </span>
  );
}
