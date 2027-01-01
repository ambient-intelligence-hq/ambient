"use client";

import { Checkbox } from "@/components/ui/checkbox";
import { taskLine, textFields } from "@/lib/ambient/task-line";

// Which of the dataset's text fields make the task line, with the line each
// example episode would get. Shown only when the source has more than a task.
export function TaskFieldsPicker({
  examples,
  value,
  onChange,
}: {
  examples: Record<string, unknown>[];
  value: string[] | null;
  onChange: (fields: string[] | null) => void;
}) {
  const fields = textFields(examples);
  if (fields.length < 2 || !fields.includes("task")) {
    return null;
  }
  const chosen = value ?? ["task"];
  const toggle = (f: string, on: boolean) => {
    const next = fields.filter((x) => (x === f ? on : chosen.includes(x)));
    const same = next.length === 1 && next[0] === "task";
    onChange(next.length === 0 || same ? null : next);
  };
  return (
    <div className="flex flex-col gap-2 border border-line bg-background p-3">
      <span className="text-muted-foreground text-xs">
        Make the task line from these fields (the dataset&apos;s own text; notes
        about filming are left out)
      </span>
      <div className="flex flex-wrap gap-x-4 gap-y-1">
        {fields.map((f) => (
          <div className="flex min-h-7 items-center gap-2" key={f}>
            <Checkbox
              checked={chosen.includes(f)}
              id={`task-field-${f}`}
              onCheckedChange={(v) => toggle(f, v === true)}
            />
            <label className="font-ds-mono text-xs" htmlFor={`task-field-${f}`}>
              {f}
            </label>
          </div>
        ))}
      </div>
      <ol className="flex flex-col border-line border-t">
        {examples.slice(0, 3).map((e, i) => (
          <li
            className="flex gap-3 border-line border-b py-2 text-[13px] last:border-b-0"
            key={String(e.episode_index ?? i)}
          >
            <span className="w-[76px] shrink-0 font-ds-mono text-muted-foreground text-xs leading-5">
              episode {String(e.episode_index ?? i)}
            </span>
            <span className="min-w-0">
              <span className="text-muted-foreground">Task: </span>
              {taskLine(e, chosen) ?? (
                <span className="text-muted-foreground">(none)</span>
              )}
            </span>
          </li>
        ))}
      </ol>
    </div>
  );
}
