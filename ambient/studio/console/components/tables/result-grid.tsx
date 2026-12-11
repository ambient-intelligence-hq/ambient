"use client";

import { ArrowDown, ArrowUp } from "lucide-react";
import { useMemo, useState } from "react";
import DataGrid, {
  type Column,
  type RenderHeaderCellProps,
  type SortColumn,
} from "react-data-grid";
import {
  alignRight,
  type ColumnSummary,
  cellText,
  columnWidth,
  type Plain,
  type QueryResult,
  type ResultColumn,
  sortRows,
  summarize,
} from "@/lib/tables/values";
import { cn } from "@/lib/utils";
import { KindIcon } from "./kind-icon";

import "react-data-grid/lib/styles.css";
import "./tables-grid.css";

const ROW = 34;
const HEADER = 78;
const MAX_HEIGHT = 560;

// The grid's own variables, pointed at the design tokens so it follows the
// theme. The rest of its look is in globals.css (.tables-grid).
const GRID_STYLE = {
  "--rdg-background-color": "var(--ds-color-panel)",
  "--rdg-border-color": "var(--ds-color-line)",
  "--rdg-color": "var(--foreground)",
  "--rdg-font-size": "13px",
  "--rdg-header-background-color": "var(--ds-color-panel)",
  "--rdg-header-draggable-background-color": "var(--ds-color-wash)",
  "--rdg-row-hover-background-color": "var(--ds-color-wash)",
  "--rdg-row-selected-background-color": "var(--ds-color-accent-soft)",
  "--rdg-row-selected-hover-background-color": "var(--ds-color-accent-soft)",
  "--rdg-selection-color": "var(--ds-brand-accent)",
  border: "none",
} as React.CSSProperties;

type Row = Plain[];

export interface CellAt {
  column: number;
  row: number;
}

// The shape under a column's name: a histogram for numbers, the true share
// for a boolean, nothing for the rest (the line keeps its height either way).
function Shape({ summary }: { summary: ColumnSummary }) {
  if (summary.bars) {
    return (
      <span
        aria-hidden="true"
        className="flex h-[18px] w-full max-w-28 items-end gap-px"
      >
        {summary.bars.map((h, i) => (
          <span
            className="min-h-px flex-1 bg-line-strong"
            // biome-ignore lint/suspicious/noArrayIndexKey: buckets are fixed positions
            key={i}
            style={{ height: `${Math.round(h * 100)}%` }}
          />
        ))}
      </span>
    );
  }
  if (summary.share !== null) {
    return (
      <span
        aria-hidden="true"
        className="flex h-[18px] w-full max-w-28 items-end"
      >
        <span className="h-1.5 w-full overflow-hidden rounded-full bg-line">
          <span
            className="block h-full bg-text-faint"
            style={{ width: `${Math.round(summary.share * 100)}%` }}
          />
        </span>
      </span>
    );
  }
  return <span aria-hidden="true" className="h-[18px]" />;
}

function Header({
  column,
  sortDirection,
  meta,
  summary,
}: RenderHeaderCellProps<Row> & {
  meta: ResultColumn;
  summary: ColumnSummary;
}) {
  const right = alignRight(meta.kind);
  return (
    <div
      className={cn(
        "flex h-full flex-col justify-center gap-1 leading-none",
        right && "items-end text-right"
      )}
      title={`${meta.name} · ${meta.type}${summary.text ? ` · ${summary.text}` : ""}`}
    >
      <span className="flex max-w-full items-center gap-1.5">
        <KindIcon kind={meta.kind} />
        <span className="truncate font-ds-mono font-medium text-[12.5px] text-foreground">
          {column.name}
        </span>
        {sortDirection === "ASC" ? (
          <ArrowUp
            aria-label="sorted ascending"
            className="size-3 shrink-0 text-brand-text"
          />
        ) : null}
        {sortDirection === "DESC" ? (
          <ArrowDown
            aria-label="sorted descending"
            className="size-3 shrink-0 text-brand-text"
          />
        ) : null}
      </span>
      <span className="max-w-full truncate font-ds-mono text-[10.5px] text-muted-foreground">
        <span className="uppercase tracking-[0.06em]">{meta.type}</span>
        {summary.text ? ` · ${summary.text}` : ""}
      </span>
      <Shape summary={summary} />
    </div>
  );
}

function CellValue({ value, meta }: { value: Plain; meta: ResultColumn }) {
  if (value === null) {
    return (
      <span className="font-ds-mono text-[12px] text-text-faint">null</span>
    );
  }
  const text = cellText(value, meta.kind);
  if (typeof value === "object") {
    return (
      <span className="font-ds-mono text-[12px] text-text-secondary">
        {text}
      </span>
    );
  }
  if (typeof value === "boolean") {
    return (
      <span className="inline-flex items-center gap-1.5 font-ds-mono text-[12px] text-text-secondary">
        <span
          aria-hidden="true"
          className={cn(
            "size-1.5 rounded-full",
            value ? "bg-good" : "bg-line-strong"
          )}
        />
        {text}
      </span>
    );
  }
  if (typeof value === "number") {
    return (
      <span className="font-ds-mono text-[12.5px] tabular-nums">{text}</span>
    );
  }
  return <>{text}</>;
}

// A query result as a grid: any number of rows and columns (only what is on
// screen is drawn), a summary of each column in its header, widths that start
// from the content and can be dragged, sorting by a click on a header, and a
// cell selection the page can follow.
export function ResultGrid({
  result,
  selected,
  onSelect,
}: {
  result: Pick<QueryResult, "columns" | "rows">;
  selected?: CellAt | null;
  onSelect?: (at: CellAt | null, row: Plain[] | null) => void;
}) {
  const [sort, setSort] = useState<readonly SortColumn[]>([]);

  const rows = useMemo(() => {
    const [by] = sort;
    return by
      ? sortRows(result.rows, Number(by.columnKey), by.direction)
      : result.rows;
  }, [result.rows, sort]);

  const columns = useMemo((): Column<Row>[] => {
    const sample = result.rows.slice(0, 50);
    const digits = String(Math.max(1, result.rows.length)).length;
    return [
      {
        cellClass:
          "text-right font-ds-mono text-[11px] text-text-faint tabular-nums select-none",
        frozen: true,
        key: "#",
        name: "",
        renderCell: ({ rowIdx }) => rowIdx + 1,
        renderHeaderCell: () => null,
        resizable: false,
        sortable: false,
        width: digits * 7 + 26,
      },
      ...result.columns.map((meta, i): Column<Row> => {
        const summary = summarize(
          meta.kind,
          result.rows.map((r) => r[i])
        );
        return {
          cellClass: cn(
            alignRight(meta.kind) && "text-right",
            "cursor-default"
          ),
          key: String(i),
          minWidth: 64,
          name: meta.name,
          renderCell: ({ row }) => <CellValue meta={meta} value={row[i]} />,
          renderHeaderCell: (p) => (
            <Header {...p} meta={meta} summary={summary} />
          ),
          resizable: true,
          sortable: true,
          width: Math.max(
            columnWidth(
              meta,
              sample.map((r) => r[i])
            ),
            // Room for the summary line, up to a point.
            Math.round(
              Math.min(
                190,
                summary.text.length * 6.4 + meta.type.length * 7 + 44
              )
            )
          ),
        };
      }),
    ];
  }, [result.columns, result.rows]);

  const height = Math.min(MAX_HEIGHT, HEADER + rows.length * ROW + 16);

  return (
    <DataGrid
      aria-label="Query result"
      className="tables-grid"
      columns={columns}
      headerRowHeight={HEADER}
      onSelectedCellChange={({ rowIdx, column, row }) => {
        if (!onSelect) {
          return;
        }
        if (rowIdx < 0 || column.key === "#" || !row) {
          onSelect(null, null);
          return;
        }
        onSelect({ column: Number(column.key), row: rowIdx }, row);
      }}
      onSortColumnsChange={(next) => {
        // One column at a time: the newest click wins.
        setSort(next.slice(-1));
        onSelect?.(null, null);
      }}
      rowClass={(_, rowIdx) =>
        selected?.row === rowIdx ? "tables-grid-row-selected" : undefined
      }
      rowHeight={ROW}
      rows={rows}
      sortColumns={sort}
      style={{ ...GRID_STYLE, blockSize: height }}
    />
  );
}
