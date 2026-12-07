"use client";

import { PanelLeftIcon } from "lucide-react";
import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { useSidebar } from "@/components/ui/sidebar";
import { cn } from "@/lib/utils";

// Top of a Library or Search page: an optional breadcrumb, the title with a
// short description, and the page's actions on the right (they wrap under on
// phones, where a sidebar button sits before the title).
export function PageHeader({
  title,
  description,
  breadcrumb,
  actions,
  className,
}: {
  title: string;
  description?: ReactNode;
  breadcrumb?: ReactNode;
  actions?: ReactNode;
  className?: string;
}) {
  const { toggleSidebar } = useSidebar();
  return (
    <header className={cn("flex flex-col gap-1.5", className)}>
      {breadcrumb ? (
        <div className="truncate text-muted-foreground text-sm">
          {breadcrumb}
        </div>
      ) : null}
      <div className="flex flex-wrap items-end gap-x-6 gap-y-4">
        <div className="min-w-0 flex-1 basis-80">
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
            <h1 className="font-semibold text-2xl tracking-tight">{title}</h1>
          </div>
          {description ? (
            <p className="mt-1 max-w-2xl text-muted-foreground text-sm">
              {description}
            </p>
          ) : null}
        </div>
        {actions ? (
          <div className="flex flex-wrap items-center gap-2">{actions}</div>
        ) : null}
      </div>
    </header>
  );
}
