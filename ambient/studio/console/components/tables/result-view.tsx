"use client";

import { ArrowRight, Check, Copy, Download, X } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { Eyebrow } from "@/components/ds";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  formatElapsed,
  fullText,
  type Plain,
  type QueryResult,
  sizeNote,
  toCsv,
  toObjects,
  videoIds,
} from "@/lib/tables/values";
import { cn } from "@/lib/utils";
import { type CellAt, ResultGrid } from "./result-grid";

// How many videos a search can be limited to from here (they go in the URL).
export const MAX_SEARCH_VIDEOS = 100;

const count = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;

// One line on a result: "First 10,000 rows · 12 columns · 68 ms".
export function resultSummary(r: QueryResult): string {
  if (r.columns.length === 0) {
    return `Done · ${formatElapsed(r.elapsedMs)}`;
  }
  return [
    r.truncated
      ? `First ${count(r.rows.length, "row")}`
      : count(r.rows.length, "row"),
    count(r.columns.length, "column"),
    formatElapsed(r.elapsedMs),
  ].join(" · ");
}

function save(name: string, type: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [done, setDone] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => clearTimeout(timer.current ?? undefined), []);
  return (
    <Button
      aria-label={label}
      onClick={async () => {
        await navigator.clipboard.writeText(text);
        setDone(true);
        timer.current = setTimeout(() => setDone(false), 1500);
      }}
      size="icon-xs"
      title={label}
      variant="ghost"
    >
      {done ? <Check className="text-good" /> : <Copy />}
    </Button>
  );
}

// What can be done with a result: take it away (copy, CSV, JSON) and, when it
// names videos, search only those. Renders nothing without rows.
export function ResultActions({
  result,
  name = "result",
  searchHref,
}: {
  result: QueryResult | null;
  // File name for downloads, without the extension.
  name?: string;
  // Where "search these videos" goes; left out when search does not apply.
  searchHref?: (ids: string[]) => string;
}) {
  if (!result || result.rows.length === 0) {
    return null;
  }
  const ids = videoIds(result).slice(0, MAX_SEARCH_VIDEOS);
  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button size="sm" variant="outline">
            <Download /> Export
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          <DropdownMenuItem
            onSelect={() => navigator.clipboard.writeText(toCsv(result))}
          >
            Copy as CSV
          </DropdownMenuItem>
          <DropdownMenuItem
            onSelect={() => save(`${name}.csv`, "text/csv", toCsv(result))}
          >
            Download CSV
          </DropdownMenuItem>
          <DropdownMenuItem
            onSelect={() =>
              save(
                `${name}.json`,
                "application/json",
                JSON.stringify(toObjects(result), null, 2)
              )
            }
          >
            Download JSON
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      {searchHref && ids.length > 0 ? (
        <Button asChild size="sm" variant="outline">
          <Link href={searchHref(ids)}>
            Search{" "}
            {ids.length === 1
              ? "this video"
              : `these ${ids.length.toLocaleString("en-US")} videos`}
            <ArrowRight />
          </Link>
        </Button>
      ) : null}
    </>
  );
}

// Every column of the selected row, with whole values: the place to read a
// long text, a list or a nested value that a cell can only hint at.
function RowInspector({
  result,
  row,
  at,
  onClose,
  searchHref,
}: {
  result: Pick<QueryResult, "columns" | "rows">;
  row: Plain[];
  at: CellAt;
  onClose: () => void;
  searchHref?: (ids: string[]) => string;
}) {
  const list = useRef<HTMLDivElement>(null);
  const active = useRef<HTMLDivElement>(null);
  // Bring the clicked column into view inside this panel only (scrollIntoView
  // would move the whole page).
  // biome-ignore lint/correctness/useExhaustiveDependencies: scroll when the selection moves
  useEffect(() => {
    const box = list.current;
    const el = active.current;
    if (!(box && el)) {
      return;
    }
    const top = el.offsetTop - box.offsetTop;
    if (top < box.scrollTop) {
      box.scrollTop = top;
    } else if (top + el.offsetHeight > box.scrollTop + box.clientHeight) {
      box.scrollTop = top + el.offsetHeight - box.clientHeight;
    }
  }, [at.column, at.row]);
  return (
    <aside
      aria-label="Selected row"
      className="flex max-h-[560px] w-full shrink-0 flex-col border-line border-t bg-bg-subtle lg:w-80 lg:border-t-0 lg:border-l"
    >
      <div className="flex h-11 shrink-0 items-center justify-between border-line border-b px-3">
        <Eyebrow>Row {(at.row + 1).toLocaleString("en-US")}</Eyebrow>
        <div className="flex items-center gap-0.5">
          <CopyButton
            label="Copy row as JSON"
            text={JSON.stringify(
              toObjects({ columns: result.columns, rows: [row] })[0],
              null,
              2
            )}
          />
          <Button
            aria-label="Close row details"
            onClick={onClose}
            size="icon-xs"
            variant="ghost"
          >
            <X />
          </Button>
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto" ref={list}>
        {result.columns.map((c, i) => {
          const value = row[i];
          const note = sizeNote(value);
          const isVideo = c.name === "video_id" && typeof value === "string";
          return (
            <div
              className={cn(
                "border-line border-b px-3 py-2.5 last:border-b-0",
                i === at.column &&
                  "bg-panel shadow-[inset_2px_0_0_var(--color-brand)]"
              )}
              // biome-ignore lint/suspicious/noArrayIndexKey: columns may share a name; their order is fixed
              key={i}
              ref={i === at.column ? active : undefined}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="min-w-0 truncate font-ds-mono font-medium text-[12px]">
                  {c.name}
                </span>
                <span className="flex shrink-0 items-center gap-1">
                  <span className="font-ds-mono text-[10px] text-muted-foreground uppercase tracking-[0.08em]">
                    {c.type}
                    {note ? ` · ${note}` : ""}
                  </span>
                  <CopyButton label={`Copy ${c.name}`} text={fullText(value)} />
                </span>
              </div>
              <pre
                className={cn(
                  "mt-0.5 max-h-48 overflow-auto whitespace-pre-wrap break-words font-ds-mono text-[12px] leading-relaxed",
                  value === null ? "text-text-faint" : "text-text-secondary"
                )}
              >
                {fullText(value)}
              </pre>
              {isVideo && searchHref ? (
                <Link
                  className="mt-1 inline-flex items-center gap-1 text-[12px] text-brand-text hover:underline"
                  href={searchHref([value])}
                >
                  Search this video <ArrowRight className="size-3" />
                </Link>
              ) : null}
            </div>
          );
        })}
      </div>
    </aside>
  );
}

function Message({
  title,
  children,
}: {
  title: string;
  children?: React.ReactNode;
}) {
  return (
    <div className="flex min-h-44 flex-col items-center justify-center gap-1.5 px-6 py-12 text-center">
      <p className="font-medium text-sm">{title}</p>
      {children ? (
        <div className="max-w-xl text-muted-foreground text-sm">{children}</div>
      ) : null}
    </div>
  );
}

function Notice({ children }: { children: React.ReactNode }) {
  return (
    <p className="border-line border-b bg-bg-subtle px-3.5 py-2 text-[12.5px] text-text-secondary">
      {children}
    </p>
  );
}

export type ResultState =
  | { status: "idle" }
  | { status: "running"; sql: string }
  | { status: "error"; message: string }
  | { status: "done"; result: QueryResult };

// What a query came back with: the grid, and the selected row in full. Also
// the states around a result: nothing run yet, running, failed, no rows.
export function ResultView({
  state,
  searchHref,
  onCancel,
}: {
  state: ResultState;
  // Where "search this video" goes; left out when search does not apply.
  searchHref?: (ids: string[]) => string;
  onCancel?: () => void;
}) {
  const [picked, setPicked] = useState<{ at: CellAt; row: Plain[] } | null>(
    null
  );
  const result = state.status === "done" ? state.result : null;
  // A new result starts with nothing selected.
  // biome-ignore lint/correctness/useExhaustiveDependencies: the result is the trigger
  useEffect(() => setPicked(null), [result]);

  if (state.status === "idle") {
    return (
      <Message title="Pick a table to see its rows">
        Or write SQL in the bar above and press Run.
      </Message>
    );
  }
  if (state.status === "running") {
    return (
      <div className="flex min-h-44 flex-col items-center justify-center gap-3 px-6 py-12">
        <Eyebrow live>Running</Eyebrow>
        {onCancel ? (
          <Button onClick={onCancel} size="sm" variant="outline">
            Stop
          </Button>
        ) : null}
      </div>
    );
  }
  if (state.status === "error") {
    return (
      <div className="px-4 py-5">
        <Eyebrow className="text-bad">The query failed</Eyebrow>
        <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-words font-ds-mono text-[12.5px] text-foreground leading-relaxed">
          {state.message}
        </pre>
      </div>
    );
  }

  const r = state.result;
  const ids = videoIds(r);

  if (r.columns.length === 0) {
    return <Message title="Done">The statement returned no table.</Message>;
  }
  return (
    <div className="flex flex-col">
      {r.truncated ? (
        <Notice>
          Only the first {r.rows.length.toLocaleString("en-US")} rows are kept
          here. Add a filter, an aggregate or a LIMIT to see the rest; column
          summaries, sorting and exports cover these rows only.
        </Notice>
      ) : null}
      {searchHref && ids.length > MAX_SEARCH_VIDEOS ? (
        <Notice>
          This result names {ids.length.toLocaleString("en-US")} videos. Search
          takes the first {MAX_SEARCH_VIDEOS}: narrow the query to choose which.
        </Notice>
      ) : null}
      <div className="flex flex-col lg:flex-row">
        <div className="min-w-0 flex-1">
          <ResultGrid
            onSelect={(at, row) => setPicked(at && row ? { at, row } : null)}
            result={r}
            selected={picked?.at}
          />
          {r.rows.length === 0 ? (
            <Message title="No rows">
              The query ran and nothing matched. The columns above are what it
              would return.
            </Message>
          ) : null}
        </div>
        {picked ? (
          <RowInspector
            at={picked.at}
            onClose={() => setPicked(null)}
            result={r}
            row={picked.row}
            searchHref={searchHref}
          />
        ) : null}
      </div>
    </div>
  );
}
