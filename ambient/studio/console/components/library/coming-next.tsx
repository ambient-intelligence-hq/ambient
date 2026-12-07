"use client";

import { ConstructionIcon } from "lucide-react";
import type { ReactNode } from "react";
import { Card } from "@/components/ui/card";
import { PageHeader } from "./page-header";

// Holds a route whose screen is not built yet (docs/studio-index-ui-plan.md),
// so links from the Library lead somewhere honest instead of a 404.
export function ComingNext({
  title,
  description,
  breadcrumb,
  what,
}: {
  title: string;
  description?: string;
  breadcrumb?: ReactNode;
  what: string;
}) {
  return (
    <div className="mx-auto flex w-full max-w-6xl flex-col gap-6 px-4 pt-7 pb-8 md:px-8">
      <PageHeader
        breadcrumb={breadcrumb}
        description={description}
        title={title}
      />
      <Card className="items-center gap-3 px-6 py-16 text-center">
        <div className="flex size-12 items-center justify-center rounded-2xl bg-muted">
          <ConstructionIcon className="size-5 text-muted-foreground" />
        </div>
        <h2 className="font-semibold text-base">
          This screen is not built yet
        </h2>
        <p className="max-w-md text-muted-foreground text-sm">{what}</p>
      </Card>
    </div>
  );
}
