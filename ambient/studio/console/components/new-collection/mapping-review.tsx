"use client";

import { CheckIcon, ChevronDownIcon, ChevronRightIcon } from "lucide-react";
import { useState } from "react";
import { Eyebrow, StatusPill } from "@/components/ds";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import type {
  ImportMapping,
  ImportPreview,
  MappingGroup,
} from "@/lib/ambient/index-types";

// "apply" brings the dataset's labels and tables in; "skip" imports plain videos.
export type MappingChoice = "apply" | "skip";

const count = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
const isScalar = (type: string) =>
  !(/\]$/.test(type) || /^(STRUCT|MAP|UNION|BLOB|LIST)/i.test(type));
const toggle = (list: string[], value: string) =>
  list.includes(value) ? list.filter((x) => x !== value) : [...list, value];

// Videos of a group inside the chosen splits.
function inSplits(g: MappingGroup, splits: string[] | null) {
  if (!splits || Object.keys(g.splits).length === 0) {
    return g.videos;
  }
  return splits.reduce((n, s) => n + (g.splits[s] ?? 0), 0);
}

// What a dataset holds and what an import would take from it: its splits and
// folders to choose from, the labels each video would get, and its tables.
// `base` is the engine's own proposal, which says what can be switched back on.
export function MappingReview({
  preview,
  base,
  choice,
  onChoice,
  onChange,
  groups,
  onGroups,
  splits,
  onSplits,
}: {
  preview: ImportPreview;
  base: ImportMapping;
  choice: MappingChoice;
  onChoice: (c: MappingChoice) => void;
  onChange: (m: ImportMapping) => void;
  groups: string[] | null;
  onGroups: (g: string[] | null) => void;
  splits: string[] | null;
  onSplits: (s: string[] | null) => void;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const mapping = preview.mapping;
  const report = preview.mapping_report;
  if (
    !(mapping && report) ||
    mapping.preset === "lerobot" ||
    mapping.preset === "files"
  ) {
    return null;
  }
  if (choice === "skip") {
    return (
      <div className="flex flex-wrap items-center gap-3 border border-line bg-panel-raised px-4 py-3 text-[13px]">
        <span className="text-text-secondary">
          Importing the videos only: no labels, filters or tables from the
          dataset.
        </span>
        <Button onClick={() => onChoice("apply")} size="sm" variant="outline">
          Use the dataset's labels
        </Button>
      </div>
    );
  }

  const all = report.groups ?? [];
  const names = all.map((g) => g.name);
  const chosen = groups ?? names;
  const splitNames = Object.keys(report.splits ?? {});
  const chosenSplits = splits ?? splitNames;
  const labelled = report.videos_labelled ?? 0;
  const withLabels = all.filter((g) => g.labelled > 0).map((g) => g.name);
  const edit = (next: Partial<ImportMapping>) =>
    onChange({ ...mapping, ...next, preset: "custom" });
  const setGroups = (next: string[]) =>
    onGroups(next.length === names.length ? null : next);

  // Filters: folder levels the proposal named, and columns of linked tables.
  const levels = mapping.videos.levels ?? [];
  const baseLevels = base.videos.levels ?? [];
  const fields = report.fields ?? {};
  const folderFilters = baseLevels
    .map((name, i) => ({ i, name }))
    .filter((x) => x.name !== "*");
  const linked = mapping.tables
    .map((t, i) => ({
      i,
      rep: report.tables.find((r) => r.name === t.name),
      t,
    }))
    .filter((x) => x.t.key && x.rep);

  return (
    <div className="flex flex-col gap-4 border border-line bg-panel-raised px-4 py-4">
      <div className="flex flex-col gap-1">
        <Eyebrow>What is in this dataset</Eyebrow>
        <p className="text-[15px]">
          {count(report.videos_found, "video")}
          {all.length > 1 ? ` in ${count(all.length, "folder")}` : ""}.
          {labelled
            ? ` ${labelled === report.videos_found ? "All" : labelled.toLocaleString("en-US")} of them come with labels.`
            : mapping.tables.length
              ? " None of them are linked to a label table."
              : ""}
        </p>
      </div>

      <div className="flex flex-col gap-1.5">
        <Eyebrow>Splits</Eyebrow>
        {splitNames.length > 1 ? (
          <div className="flex flex-wrap gap-x-5 gap-y-1">
            {splitNames.map((s) => (
              <label
                className="flex min-h-7 items-center gap-2 text-[13px]"
                key={s}
              >
                <Checkbox
                  checked={chosenSplits.includes(s)}
                  onCheckedChange={() => {
                    const next = toggle(chosenSplits, s);
                    // None ticked would import nothing: treat it as all.
                    onSplits(
                      next.length === 0 || next.length === splitNames.length
                        ? null
                        : next
                    );
                  }}
                />
                <span className="font-ds-mono">{s}</span>
                <span className="font-ds-mono text-[11px] text-muted-foreground">
                  {(report.splits?.[s] ?? 0).toLocaleString("en-US")}
                </span>
              </label>
            ))}
          </div>
        ) : (
          <p className="text-[13px] text-muted-foreground">
            {splitNames.length === 1
              ? `One split, ${splitNames[0]}: every video is in it.`
              : "This dataset has no splits (no train or test folders, files or column)."}
          </p>
        )}
      </div>

      {all.length > 1 ? (
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Eyebrow className="mr-1">Folders to import</Eyebrow>
            <Button onClick={() => onGroups(null)} size="sm" variant="outline">
              All
            </Button>
            {withLabels.length && withLabels.length < names.length ? (
              <Button
                onClick={() => setGroups(withLabels)}
                size="sm"
                variant="outline"
              >
                With labels only
              </Button>
            ) : null}
            <Button onClick={() => onGroups([])} size="sm" variant="outline">
              None
            </Button>
          </div>
          <div className="border border-line bg-panel">
            {all.map((g) => {
              const isOpen = open === g.name;
              const n = inSplits(g, splits);
              return (
                <div
                  className="border-line border-b last:border-b-0"
                  key={g.name}
                >
                  <div className="flex items-center gap-3 px-3 py-2.5">
                    <Checkbox
                      aria-label={`Import ${g.name}`}
                      checked={chosen.includes(g.name)}
                      onCheckedChange={() => setGroups(toggle(chosen, g.name))}
                    />
                    <button
                      aria-expanded={isOpen}
                      className="flex min-w-0 flex-1 items-center gap-3 text-left outline-none focus-visible:ring-[3px] focus-visible:ring-ring/30"
                      onClick={() => setOpen(isOpen ? null : g.name)}
                      type="button"
                    >
                      <span className="flex min-w-0 flex-1 flex-col">
                        <span className="truncate font-ds-mono text-[13px]">
                          {g.name}
                        </span>
                        <span className="text-muted-foreground text-xs">
                          {count(n, "video")}
                          {g.variants.length
                            ? ` · ${count(g.variants.length, "sub-folder")}`
                            : ""}
                        </span>
                      </span>
                      {g.labelled ? (
                        <StatusPill
                          tone={g.rows_unmatched ? "neutral" : "good"}
                        >
                          {g.labelled} of {g.videos} labelled
                        </StatusPill>
                      ) : labelled ? (
                        <span className="text-text-faint text-xs">No labels</span>
                      ) : null}
                      {isOpen ? (
                        <ChevronDownIcon className="size-4 shrink-0 text-muted-foreground" />
                      ) : (
                        <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground" />
                      )}
                    </button>
                  </div>
                  {isOpen ? <GroupDetail g={g} /> : null}
                </div>
              );
            })}
          </div>
        </div>
      ) : null}

      <div className="flex flex-col gap-2 border-line border-t pt-3">
        <Eyebrow>Search filters on each video</Eyebrow>
        <div className="grid gap-x-6 gap-y-1.5 sm:grid-cols-2">
          {folderFilters.map(({ name, i }) => {
            const on = levels[i] === name;
            const f = fields[name];
            // Splits and folders drive the lists above, so they stay on.
            const fixed = name === "split" || name === "group";
            return (
              <FilterRow
                checked={on}
                disabled={fixed}
                hint={
                  f
                    ? `${count(f.distinct, "value")}, from folder names`
                    : "from folder names"
                }
                key={`folder-${name}`}
                name={name}
                onToggle={() =>
                  edit({
                    videos: {
                      levels: baseLevels.map((b, j) =>
                        j === i ? (on ? "*" : b) : (levels[j] ?? "*")
                      ),
                    },
                  })
                }
              />
            );
          })}
          {linked.flatMap(({ t, i, rep }) =>
            (rep?.columns ?? [])
              .filter(
                (c) =>
                  c.name !== t.key &&
                  isScalar(c.type) &&
                  !(t.folder_column && c.name === "folder")
              )
              .map((c) => {
                const on = c.name in t.promote;
                const f = on ? fields[t.promote[c.name]] : undefined;
                return (
                  <FilterRow
                    checked={on}
                    hint={
                      f
                        ? f.distinct <= 3
                          ? f.values.map((v) => v.value).join(", ")
                          : `${count(f.distinct, "value")} on ${count(f.videos, "video")}`
                        : `column of ${t.name}`
                    }
                    key={`${t.name}-${c.name}`}
                    name={c.name}
                    onToggle={() => {
                      const promote = { ...t.promote };
                      if (on) {
                        delete promote[c.name];
                      } else {
                        promote[c.name] = c.name;
                      }
                      edit({
                        tables: mapping.tables.map((x, j) =>
                          j === i ? { ...x, promote } : x
                        ),
                      });
                    }}
                  />
                );
              })
          )}
        </div>
        {linked.length ? (
          <p className="text-muted-foreground text-xs">
            Unticked columns are not lost: they stay in the tables below.
          </p>
        ) : null}
      </div>

      {report.tables.length ? (
        <div className="flex flex-col gap-1 border-line border-t pt-3 text-[13px]">
          <Eyebrow>Tables added to the collection</Eyebrow>
          {report.tables.map((t) => (
            <p key={t.name}>
              <span className="font-ds-mono">{t.name}</span>{" "}
              <span className="text-muted-foreground">
                {count(t.rows, "row")}
                {(t.files ?? 1) > 1 ? ` from ${t.files} files` : ""},{" "}
                {t.key
                  ? `one video per row through its ${t.key} column`
                  : "not linked to videos"}
              </span>
            </p>
          ))}
        </div>
      ) : null}

      {(preview.mapping_notes ?? []).map((n) => (
        <p className="text-muted-foreground text-xs" key={n}>
          {n}
        </p>
      ))}

      <div>
        <Button onClick={() => onChoice("skip")} size="sm" variant="ghost">
          Import the videos only, without labels or tables
        </Button>
      </div>
    </div>
  );
}

function FilterRow({
  name,
  hint,
  checked,
  disabled,
  onToggle,
}: {
  name: string;
  hint: string;
  checked: boolean;
  disabled?: boolean;
  onToggle: () => void;
}) {
  return (
    <label className="flex min-h-7 min-w-0 items-center gap-2 text-[13px]">
      <Checkbox
        checked={checked}
        disabled={disabled}
        onCheckedChange={onToggle}
      />
      <span className="font-ds-mono">{name}</span>
      <span className="truncate text-muted-foreground text-xs">{hint}</span>
    </label>
  );
}

function GroupDetail({ g }: { g: MappingGroup }) {
  return (
    <div className="flex flex-col gap-2 border-line border-t bg-wash px-3 py-3 pl-10 text-[13px]">
      {g.variants.length ? (
        <p className="text-muted-foreground">
          Sub-folders, kept as <span className="font-ds-mono">variant</span>:{" "}
          <span className="font-ds-mono text-foreground">
            {g.variants.join(", ")}
          </span>
        </p>
      ) : null}
      {Object.keys(g.splits).length > 1 ? (
        <p className="text-muted-foreground">
          {Object.entries(g.splits)
            .map(([s, n]) => `${s} ${n.toLocaleString("en-US")}`)
            .join(" · ")}
        </p>
      ) : null}
      {g.sample ? (
        <>
          <p className="flex items-center gap-1.5 text-muted-foreground">
            <CheckIcon className="size-3.5 text-good" />
            Labels come from the {g.sample.table} table. Its first rows for this
            folder:
          </p>
          <div className="overflow-x-auto">
            <table className="w-full table-fixed border-collapse text-xs">
              <thead>
                <tr className="text-left text-muted-foreground">
                  {g.sample.columns.map((c) => (
                    <th
                      className="border-line border-b py-1.5 pr-3 font-normal"
                      key={c}
                    >
                      {c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {g.sample.rows.map((row, r) => (
                  // biome-ignore lint/suspicious/noArrayIndexKey: rows have no id and never reorder
                  <tr key={r}>
                    {row.map((cell, c) => (
                      <td
                        className="truncate border-line border-b py-1.5 pr-3 font-ds-mono"
                        // biome-ignore lint/suspicious/noArrayIndexKey: cells follow the columns
                        key={c}
                        title={String(cell ?? "")}
                      >
                        {cell === null ? "" : String(cell)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : (
        <p className="text-muted-foreground">
          No label table points at these videos.
        </p>
      )}
      {g.rows_unmatched ? (
        <p className="text-muted-foreground">
          {count(g.rows_unmatched, "row")}{" "}
          {g.rows_unmatched === 1 ? "names a video" : "name videos"} not in the
          dataset ({g.unmatched_sample.join(", ")}
          {g.rows_unmatched > g.unmatched_sample.length ? ", …" : ""}).{" "}
          {g.rows_unmatched === 1 ? "It stays" : "They stay"} in the table
          without a video.
        </p>
      ) : null}
    </div>
  );
}
