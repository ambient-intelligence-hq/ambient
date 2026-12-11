"use client";

import {
  CheckIcon,
  ChevronDownIcon,
  GlobeIcon,
  LockIcon,
  type LucideIcon,
  UsersIcon,
} from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  parseVisibility,
  VISIBILITIES,
  VISIBILITY_LABELS,
  type Visibility,
} from "@/lib/results/visibility";

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

const ICONS: Record<Visibility, LucideIcon> = {
  link: GlobeIcon,
  members: UsersIcon,
  private: LockIcon,
};

const HINTS: Record<Visibility, string> = {
  link: "No sign-in needed",
  members: "Anyone signed in who has the link",
  private: "Nobody else can open the link",
};

// Who may open this page, set by the person whose agent saved it, with a
// button to copy its link. Shown to that person only. The link stays the same
// whatever they pick.
export function VisibilityControl({
  pageId,
  visibility,
}: {
  pageId: string;
  visibility: Visibility;
}) {
  const router = useRouter();
  const [value, setValue] = useState(visibility);
  const [saving, setSaving] = useState(false);
  const [copied, setCopied] = useState(false);
  const Icon = ICONS[value];

  const onChange = useCallback(
    async (picked: string) => {
      const next = parseVisibility(picked);
      if (!next || next === value) {
        return;
      }
      const before = value;
      setValue(next);
      setSaving(true);
      try {
        const res = await fetch(`${base}/api/results/${pageId}`, {
          body: JSON.stringify({ visibility: next }),
          headers: { "Content-Type": "application/json" },
          method: "PATCH",
        });
        if (!res.ok) {
          throw new Error(String(res.status));
        }
        toast.success(`Now open to: ${VISIBILITY_LABELS[next].toLowerCase()}.`);
        router.refresh();
      } catch {
        setValue(before);
        toast.error("Could not change who can open this page. Try again.");
      } finally {
        setSaving(false);
      }
    },
    [pageId, router, value]
  );

  const copy = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(
        `${window.location.origin}${base}/r/${pageId}`
      );
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      toast.error("Could not copy. Copy the address from the address bar.");
    }
  }, [pageId]);

  return (
    <div className="flex flex-wrap items-center gap-2">
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            aria-label={`Who can open this page: ${VISIBILITY_LABELS[value]}`}
            className="gap-2 pl-1"
            disabled={saving}
            variant="ghost"
          >
            <span className="flex size-7 items-center justify-center rounded-full bg-muted text-foreground">
              <Icon className="size-3.5" />
            </span>
            {VISIBILITY_LABELS[value]}
            <ChevronDownIcon className="size-3.5 text-muted-foreground" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-72">
          <DropdownMenuRadioGroup onValueChange={onChange} value={value}>
            {VISIBILITIES.map((v) => {
              const ItemIcon = ICONS[v];
              return (
                <DropdownMenuRadioItem
                  className="items-start gap-2.5 py-2"
                  key={v}
                  value={v}
                >
                  <ItemIcon className="mt-0.5 size-4 text-muted-foreground" />
                  <span className="flex flex-col gap-0.5">
                    <span className="font-medium text-sm">
                      {VISIBILITY_LABELS[v]}
                    </span>
                    <span className="text-text-secondary text-xs">
                      {HINTS[v]}
                    </span>
                  </span>
                </DropdownMenuRadioItem>
              );
            })}
          </DropdownMenuRadioGroup>
        </DropdownMenuContent>
      </DropdownMenu>
      <Button onClick={copy} variant="outline">
        {copied ? (
          <CheckIcon className="size-3.5" />
        ) : (
          <Icon className="size-3.5" />
        )}
        {copied
          ? "Copied"
          : value === "private"
            ? "Copy private link"
            : "Copy link"}
      </Button>
    </div>
  );
}
