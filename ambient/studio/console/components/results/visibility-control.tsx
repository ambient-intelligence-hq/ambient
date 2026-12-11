"use client";

import { useRouter } from "next/navigation";
import { useCallback, useState } from "react";
import { toast } from "sonner";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  parseVisibility,
  VISIBILITIES,
  VISIBILITY_LABELS,
  type Visibility,
} from "@/lib/results/visibility";

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

// Who may open this page, set by the person whose agent saved it. Shown to
// that person only. The link stays the same whatever they pick.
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

  return (
    <div className="flex flex-col items-start gap-1.5">
      <span className="font-ds-mono text-[11px] text-muted-foreground uppercase tracking-wider">
        Who can open this
      </span>
      <Select disabled={saving} onValueChange={onChange} value={value}>
        <SelectTrigger aria-label="Who can open this page" className="min-w-60">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {VISIBILITIES.map((v) => (
            <SelectItem key={v} value={v}>
              {VISIBILITY_LABELS[v]}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}
