"use client";

import { PanelLeftIcon } from "lucide-react";
import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { useSidebar } from "@/components/ui/sidebar";

// Top of a Library or Search page: the sidebar toggle, a title with a short
// description, and the page's actions on the right (they wrap under on phones).
export function PageHeader({
  title,
  description,
  breadcrumb,
  actions,
}: {
  title: string;
  description?: ReactNode;
  breadcrumb?: ReactNode;
  actions?: ReactNode;
}) {
  const { toggleSidebar } = useSidebar();
  return (
    <header className="flex flex-col gap-4 pb-6">
      <div className="flex h-8 items-center gap-2">
        <Button
          aria-label="Toggle sidebar"
          className="-ml-2"
          onClick={toggleSidebar}
          size="icon-sm"
          variant="ghost"
        >
          <PanelLeftIcon className="size-4" />
        </Button>
        {breadcrumb ? (
          <div className="truncate text-muted-foreground text-sm">
            {breadcrumb}
          </div>
        ) : null}
      </div>
      <div className="flex flex-wrap items-end gap-x-6 gap-y-4">
        <div className="min-w-0 flex-1 basis-80">
          <h1 className="font-semibold text-2xl tracking-tight">{title}</h1>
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
