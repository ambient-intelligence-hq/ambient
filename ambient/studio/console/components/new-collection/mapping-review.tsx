"use client";

import { AlertCircleIcon, CheckIcon } from "lucide-react";
import { Chip, Eyebrow, StatusPill } from "@/components/ds";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type {
  ImportMapping,
  ImportPreview,
  MappingTable,
  MappingTableReport,
} from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";

export type MappingChoice = "apply" | "skip" | null;

const PRESETS: Record<string, string> = {
  custom: "Edited mapping",
  folders: "Folder names",
  inferred: "Found in the dataset's table",
  video_folder: "Hub metadata file",
};
const NONE = "__none__";
const INPUT =
  "h-[34px] w-full rounded-md border border-line-strong bg-background px-2.5 font-ds-mono text-[12.5px] outline-none placeholder:text-text-faint focus-visible:ring-[3px] focus-visible:ring-ring/30";

const count = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

const isText = (type: string) => /^(VARCHAR|TEXT)/i.test(type);
const isScalar = (type: string) =>
  !(/\]$/.test(type) || /^(STRUCT|MAP|UNION|BLOB|LIST)/i.test(type));

// A field name from a column name, as the engine writes it.
const fieldName = (column: string) =>
  column
    .replace(/[^A-Za-z0-9_]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .toLowerCase() || "col";

function Counts({ report }: { report: MappingTableReport }) {
  if (report.rows_matched === undefined) {
    return (
      <p className="text-muted-foreground text-xs">
        {count(report.rows, "row")}. Not linked to videos: pick the column that
        names each row's video to link it.
      </p>
    );
  }
  const bad = report.rows_unmatched ?? 0;
  const lonely = report.videos_without_rows ?? 0;
  return (
    <div className="flex flex-col gap-1 text-xs">
      <p className="flex flex-wrap items-center gap-x-2 gap-y-1">
        {bad === 0 ? (
          <CheckIcon className="size-3.5 text-good" />
        ) : (
          <AlertCircleIcon className="size-3.5 text-brand-text" />
        )}
        <span>
          {report.rows_matched.toLocaleString("en-US")} of{" "}
          {count(report.rows, "row")} point at a video here
        </span>
        <span className="text-muted-foreground">
          · {count(report.videos_matched ?? 0, "video")} with rows
          {lonely ? `, ${lonely.toLocaleString("en-US")} without` : ""}
        </span>
      </p>
      {bad > 0 && report.unmatched_sample?.length ? (
        <p className="text-muted-foreground">
          No video for: {report.unmatched_sample.join(", ")}
          {bad > report.unmatched_sample.length ? ", …" : ""}. Those rows stay
          in the table without a video.
        </p>
      ) : null}
    </div>
  );
}

function TableReview({
  table,
  report,
  onChange,
}: {
  table: MappingTable;
  report?: MappingTableReport;
  onChange: (t: MappingTable) => void;
}) {
  const columns = report?.columns ?? [];
  const keys = columns.filter((c) => isText(c.type));
  const fields = columns.filter(
    (c) => c.name !== table.key && isScalar(c.type)
  );
  return (
    <div className="flex flex-col gap-3 border-line border-t pt-3.5">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-ds-mono font-medium text-[13px]">
          {table.name}
        </span>
        <span className="font-ds-mono text-[11px] text-muted-foreground">
          {table.files.length === 1
            ? table.files[0]
            : `${table.files.length} ${table.format} files`}
          {report ? ` · ${count(columns.length, "column")}` : ""}
        </span>
      </div>
      <div className="flex flex-wrap items-end gap-x-5 gap-y-3">
        <label className="flex w-full max-w-60 flex-col gap-1.5">
          <Eyebrow>Column naming the video</Eyebrow>
          <Select
            onValueChange={(v) =>
              onChange({
                ...table,
                key: v === NONE ? null : v,
                promote: v === NONE ? {} : table.promote,
              })
            }
            value={table.key ?? NONE}
          >
            <SelectTrigger className="h-[34px] font-ds-mono text-[12.5px]">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={NONE}>None (table only)</SelectItem>
              {keys.map((c) => (
                <SelectItem key={c.name} value={c.name}>
                  {c.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </label>
        {report ? <Counts report={report} /> : null}
      </div>
      {table.key && fields.length > 0 ? (
        <fieldset className="flex flex-col gap-1.5">
          <legend className="pb-1.5 font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
            Columns copied onto each video as search filters
          </legend>
          <div className="grid grid-cols-[repeat(auto-fill,minmax(200px,1fr))] gap-x-4">
            {fields.map((c) => {
              const on = c.name in table.promote;
              return (
                <label
                  className="flex min-h-7 items-center gap-2 text-[13px]"
                  key={c.name}
                >
                  <Checkbox
                    checked={on}
                    onCheckedChange={(v) => {
                      const promote = { ...table.promote };
                      if (v === true) {
                        promote[c.name] = fieldName(c.name);
                      } else {
                        delete promote[c.name];
                      }
                      onChange({ ...table, promote });
                    }}
                  />
                  <span className="truncate font-ds-mono text-[12.5px]">
                    {c.name}
                  </span>
                  <span className="font-ds-mono text-[10px] text-muted-foreground uppercase">
                    {c.type}
                  </span>
                </label>
              );
            })}
          </div>
          <span className="text-muted-foreground text-xs">
            Tick columns that describe the whole video (a category, a split).
            Every column stays in the {table.name} table either way.
          </span>
        </fieldset>
      ) : null}
    </div>
  );
}

// The step between reading a dataset and importing it: how its files map to
// videos, fields and tables, as proposed by the engine, for the person to
// adjust and then accept or decline. Nothing here is applied until accepted.
export function MappingReview({
  preview,
  choice,
  onChoice,
  onChange,
  loading,
}: {
  // The preview of the mapping under review (the proposal, or the edited one).
  preview: ImportPreview;
  choice: MappingChoice;
  onChoice: (c: MappingChoice) => void;
  onChange: (m: ImportMapping) => void;
  loading: boolean;
}) {
  const { mapping } = preview;
  if (!mapping || mapping.preset === "lerobot" || mapping.preset === "files") {
    return null;
  }
  const edit = (next: Partial<ImportMapping>) =>
    onChange({ ...mapping, ...next, preset: "custom" });
  const reports = new Map(
    (preview.mapping_report?.tables ?? []).map((t) => [t.name, t])
  );
  const fields = Object.entries(preview.metadata).filter(
    ([k]) => k !== "path" && k !== "dataset"
  );
  const outside = preview.mapping_report?.videos_outside_pattern ?? 0;

  return (
    <div
      className={cn(
        "flex flex-col gap-4 border bg-panel-raised px-4 py-4",
        choice === null ? "border-brand" : "border-line"
      )}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <Eyebrow live={choice === null}>How this dataset maps</Eyebrow>
        <StatusPill tone="neutral">
          {PRESETS[mapping.preset] ?? mapping.preset}
        </StatusPill>
        <span className="text-muted-foreground text-xs">
          Check this before importing: it decides which labels land on which
          video.
        </span>
      </div>

      {(preview.mapping_notes ?? []).map((n) => (
        <p className="text-[13px] text-text-secondary" key={n}>
          {n}
        </p>
      ))}

      {
        <label className="flex max-w-md flex-col gap-1.5">
          <Eyebrow>Fields from folder names</Eyebrow>
          <input
            className={INPUT}
            onChange={(e) =>
              edit({
                videos: e.target.value.trim()
                  ? { pattern: e.target.value.trim() }
                  : {},
              })
            }
            placeholder="{split}/{label}  (empty for none)"
            value={mapping.videos.pattern ?? ""}
          />
          <span className="text-muted-foreground text-xs">
            One part per folder level: {"{name}"} makes a field, * skips the
            level.
            {outside
              ? ` ${count(outside, "video")} sit at another depth and get no fields.`
              : ""}
          </span>
        </label>
      }

      {mapping.tables.map((t, i) => (
        <TableReview
          key={t.name}
          onChange={(next) =>
            edit({
              tables: mapping.tables.map((x, j) => (j === i ? next : x)),
            })
          }
          report={reports.get(t.name)}
          table={t}
        />
      ))}

      <div className="flex flex-col gap-1.5 border-line border-t pt-3.5">
        <Eyebrow>Each video would get</Eyebrow>
        {fields.length ? (
          <div className="flex flex-wrap gap-1.5">
            {fields.map(([k, f]) => (
              <Chip key={k} title={f.values.map((v) => v.value).join(", ")}>
                {k}
                <span className="pl-1.5 text-muted-foreground">
                  {f.distinct === 1
                    ? f.values[0]?.value
                    : `${f.distinct} values`}
                </span>
              </Chip>
            ))}
          </div>
        ) : (
          <span className="text-muted-foreground text-xs">
            No fields: this mapping only adds tables.
          </span>
        )}
        {mapping.tables.length ? (
          <span className="text-muted-foreground text-xs">
            Tables added to the collection:{" "}
            {mapping.tables.map((t) => t.name).join(", ")}.
          </span>
        ) : null}
      </div>

      <div className="flex flex-wrap items-center gap-2.5">
        <Button
          disabled={loading}
          onClick={() => onChoice("apply")}
          size="sm"
          type="button"
          variant={choice === "apply" ? "default" : "outline"}
        >
          {choice === "apply" ? <CheckIcon /> : null}
          Use this mapping
        </Button>
        <Button
          disabled={loading}
          onClick={() => onChoice("skip")}
          size="sm"
          type="button"
          variant={choice === "skip" ? "default" : "outline"}
        >
          {choice === "skip" ? <CheckIcon /> : null}
          Import the videos only
        </Button>
        {choice === null ? (
          <span className="text-brand-text text-xs">
            Choose one to continue.
          </span>
        ) : null}
      </div>
    </div>
  );
}
