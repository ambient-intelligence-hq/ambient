"use client";

import { Columns3, History, Lightbulb, Play, Square } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import useSWR from "swr";
import { CornerBox, Eyebrow } from "@/components/ds";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import {
  type IndexApiError,
  indexApi,
  indexFetcher,
  indexPath,
} from "@/lib/ambient/index-client";
import {
  type OpenProgress,
  type OpenTables,
  openTables,
  queryErrorText,
} from "@/lib/tables/duckdb";
import {
  exampleQueries,
  formatBytes,
  kindOfSql,
  sqlName,
  type TableFile,
  type TablesManifest,
} from "@/lib/tables/values";
import { cn } from "@/lib/utils";
import { KindIcon } from "./kind-icon";
import {
  ResultActions,
  type ResultState,
  ResultView,
  resultSummary,
} from "./result-view";
import { SqlEditor, type SqlEditorHandle } from "./sql-editor";

const HISTORY = 20;
const historyKey = (id: string) => `ambient.tables.history.${id}`;

function readHistory(id: string): string[] {
  try {
    const v = JSON.parse(localStorage.getItem(historyKey(id)) ?? "[]");
    return Array.isArray(v) ? v.filter((x) => typeof x === "string") : [];
  } catch {
    return [];
  }
}

const firstRows = (table: string) =>
  `SELECT * FROM ${sqlName(table)} LIMIT 1000`;

const oneLine = (sql: string, max = 72) => {
  const s = sql.replace(/\s+/g, " ").trim();
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
};

// The tables as a row of chips: a click shows that table's rows. The chosen
// one is marked, which is how a visitor browses without writing any SQL.
export function TablePicker({
  tables,
  active,
  onPick,
  disabled,
}: {
  tables: TableFile[];
  active: string | null;
  onPick: (table: string) => void;
  disabled?: boolean;
}) {
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
      {tables.map((t) => (
        <button
          aria-pressed={t.table === active}
          className={cn(
            "flex items-center gap-2 rounded-md border px-2.5 py-1 font-ds-mono text-[12.5px] transition-colors disabled:opacity-50",
            t.table === active
              ? "border-brand bg-accent-soft text-foreground"
              : "border-line text-text-secondary hover:bg-wash hover:text-foreground"
          )}
          disabled={disabled}
          key={t.table}
          onClick={() => onPick(t.table)}
          title={t.note || undefined}
          type="button"
        >
          <span className="font-medium">{t.table}</span>
          <span className="text-[11px] text-muted-foreground tabular-nums">
            {t.rows.toLocaleString("en-US")}
          </span>
        </button>
      ))}
    </div>
  );
}

// Every table with its columns and types, for writing a query: a click on a
// column puts its name into the query.
export function SchemaList({
  tables,
  onInsert,
}: {
  tables: TableFile[];
  onInsert: (text: string) => void;
}) {
  return (
    <div className="max-h-[420px] overflow-y-auto">
      {tables.map((t) => (
        <section className="border-line border-b last:border-b-0" key={t.table}>
          <div className="px-3 pt-2.5 pb-1">
            <div className="flex items-baseline justify-between gap-3">
              <span className="font-ds-mono font-medium text-[12.5px]">
                {t.table}
              </span>
              <span className="font-ds-mono text-[10px] text-muted-foreground uppercase tracking-[0.08em]">
                {t.rows.toLocaleString("en-US")} rows ·{" "}
                {formatBytes(t.size_bytes)}
              </span>
            </div>
            {t.note ? (
              <p className="mt-0.5 text-[12px] text-muted-foreground leading-snug">
                {t.note}
              </p>
            ) : null}
          </div>
          <ul className="pb-1.5">
            {t.columns.map((c) => (
              <li key={c.name}>
                <button
                  className="flex w-full items-center gap-2 px-3 py-1 text-left hover:bg-wash"
                  onClick={() => onInsert(sqlName(c.name))}
                  title={`Add ${c.name} to the query`}
                  type="button"
                >
                  <KindIcon kind={kindOfSql(c.type)} />
                  <span className="min-w-0 flex-1 truncate font-ds-mono text-[12px] text-text-secondary">
                    {c.name}
                  </span>
                  <span className="shrink-0 font-ds-mono text-[10px] text-muted-foreground uppercase tracking-[0.08em]">
                    {c.type}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}

function Notice({
  title,
  children,
  action,
}: {
  title: string;
  children: React.ReactNode;
  action?: React.ReactNode;
}) {
  return (
    <CornerBox className="flex flex-col items-center gap-2 px-6 py-14 text-center">
      <p className="font-medium text-base tracking-[-0.015em]">{title}</p>
      <p className="max-w-xl text-muted-foreground text-sm">{children}</p>
      {action ? <div className="mt-2">{action}</div> : null}
    </CornerBox>
  );
}

function progressText(p: OpenProgress | null): string {
  if (!p || p.step === "engine") {
    return "Starting the query engine";
  }
  return `Loading ${p.table} · ${p.done + 1} of ${p.of}`;
}

// A collection's tables, explored with SQL. The dataset's own tables (and the
// collection's videos) are loaded into DuckDB in the browser, so queries run on
// this computer; a result that names videos can be handed to search.
export function TablesTab({
  collectionId,
  collectionName,
  isAdmin,
}: {
  collectionId: string;
  collectionName?: string;
  isAdmin: boolean;
}) {
  const manifest = useSWR<TablesManifest, IndexApiError>(
    indexPath(`collections/${encodeURIComponent(collectionId)}/tables/files`),
    indexFetcher,
    { revalidateOnFocus: false, shouldRetryOnError: false }
  );
  const tables = manifest.data?.data ?? [];
  const buildId = manifest.data?.build_id ?? null;

  const editor = useRef<SqlEditorHandle>(null);
  const [sql, setSql] = useState("");
  const [state, setState] = useState<ResultState>({ status: "idle" });
  // The query the result on screen came from: it decides which table chip is lit.
  const [shown, setShown] = useState("");
  const [history, setHistory] = useState<string[]>([]);
  useEffect(() => setHistory(readHistory(collectionId)), [collectionId]);

  const [db, setDb] = useState<OpenTables | null>(null);
  const [progress, setProgress] = useState<OpenProgress | null>(null);
  const [openError, setOpenError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  // Each run gets a number; a result that is not the newest is dropped.
  const runId = useRef(0);

  const run = useCallback(
    async (target: OpenTables | null, text: string, remember = true) => {
      const query = text.trim();
      if (!(target && query)) {
        return;
      }
      runId.current += 1;
      const mine = runId.current;
      await target.cancel();
      setState({ sql: query, status: "running" });
      setShown(query);
      try {
        const result = await target.run(query);
        if (mine !== runId.current) {
          return;
        }
        setState({ result, status: "done" });
        if (!remember) {
          return;
        }
        setHistory((h) => {
          const next = [query, ...h.filter((x) => x !== query)].slice(
            0,
            HISTORY
          );
          try {
            localStorage.setItem(
              historyKey(collectionId),
              JSON.stringify(next)
            );
          } catch {
            // Storage may be full or off; the list still works for this visit.
          }
          return next;
        });
      } catch (e) {
        if (mine === runId.current) {
          setState({ message: queryErrorText(e), status: "error" });
        }
      }
    },
    [collectionId]
  );

  // Load the tables once they are known (and again after a rebuild), then show
  // the first one so the tab never opens empty.
  // biome-ignore lint/correctness/useExhaustiveDependencies: the build and the retry count are the triggers
  useEffect(() => {
    const m = manifest.data;
    if (!m || m.data.length === 0) {
      return;
    }
    let stale = false;
    let opened: OpenTables | null = null;
    setDb(null);
    setOpenError(null);
    setProgress({ step: "engine" });
    openTables(m, (p) => !stale && setProgress(p))
      .then((o) => {
        if (stale) {
          // biome-ignore lint/suspicious/noNestedPromises: closing a late arrival is fire-and-forget
          o.close().catch(() => undefined);
          return;
        }
        opened = o;
        setDb(o);
        const start = firstRows(m.data[0].table);
        setSql((current) => current || start);
        // Not something the person wrote: keep it out of their history.
        run(o, start, false);
      })
      .catch((e) => !stale && setOpenError(queryErrorText(e)));
    return () => {
      stale = true;
      runId.current += 1;
      opened?.close().catch(() => undefined);
    };
  }, [buildId, attempt]);

  const schema = useMemo(
    () =>
      Object.fromEntries(
        tables.map((t) => [t.table, t.columns.map((c) => c.name)])
      ),
    [tables]
  );
  const examples = useMemo(() => exampleQueries(tables), [tables]);

  const [rebuilding, setRebuilding] = useState(false);
  const rebuild = async () => {
    setRebuilding(true);
    try {
      await indexApi.rebuildTables(collectionId);
      await manifest.mutate();
    } catch (e) {
      toast.error(`Could not build the tables: ${(e as Error).message}`);
    } finally {
      setRebuilding(false);
    }
  };
  const rebuildButton = (label: string) =>
    isAdmin ? (
      <Button disabled={rebuilding} onClick={rebuild} size="sm">
        {rebuilding ? "Building…" : label}
      </Button>
    ) : undefined;

  if (manifest.isLoading) {
    return <div aria-busy="true" className="min-h-60" />;
  }
  if (manifest.error && manifest.error.status !== 404) {
    return (
      <Notice title="Could not load the tables">
        {manifest.error.message}
      </Notice>
    );
  }
  if (
    manifest.error ||
    (manifest.data && !manifest.data.needs_rebuild && tables.length === 0)
  ) {
    return (
      <Notice action={rebuildButton("Build tables")} title="No tables yet">
        Tables hold a collection's videos and the data its datasets ship with
        (episodes, per-frame values). They are built when an import finishes.
        {isAdmin ? "" : " An admin can build them from here."}
      </Notice>
    );
  }
  if (manifest.data?.needs_rebuild) {
    return (
      <Notice
        action={rebuildButton("Rebuild tables")}
        title="These tables need a rebuild"
      >
        They were built before the Studio could read tables in the browser.
        {isAdmin
          ? " Rebuilding reads the dataset again and takes a few seconds."
          : " Ask an admin to rebuild them."}
      </Notice>
    );
  }

  const setAndRun = (text: string, remember = true) => {
    setSql(text);
    run(db, text, remember);
  };
  const stop = () => {
    runId.current += 1;
    db?.cancel();
    setState({ status: "idle" });
  };
  const runEditor = () => run(db, editor.current?.runnable() ?? sql);
  const running = state.status === "running";
  const result = state.status === "done" ? state.result : null;
  const active =
    tables.find((t) => firstRows(t.table) === shown)?.table ?? null;
  const built = manifest.data?.built_at;
  const searchHref = (ids: string[]) =>
    `/search?collection=${encodeURIComponent(collectionId)}&videos=${ids.map(encodeURIComponent).join(",")}`;

  return (
    <CornerBox className="flex flex-col">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-line border-b px-3 py-2.5">
        <TablePicker
          active={active}
          disabled={!db}
          // Browsing, not something the person wrote: keep it out of history.
          onPick={(t) => setAndRun(firstRows(t), false)}
          tables={tables}
        />
        <div className="flex items-center gap-1.5">
          <ResultActions
            name={collectionName ? `${collectionName}-tables` : "tables"}
            result={result}
            searchHref={searchHref}
          />
        </div>
      </div>

      <div className="flex flex-wrap items-start gap-2 border-line border-b bg-bg-subtle px-3 py-2">
        <div className="min-w-[240px] flex-1 rounded-md border border-line bg-panel px-1 focus-within:border-line-strong">
          <SqlEditor
            onChange={setSql}
            onRun={runEditor}
            ref={editor}
            schema={schema}
            value={sql}
          />
        </div>
        <div className="flex items-center gap-1.5">
          <Popover>
            <PopoverTrigger asChild>
              <Button size="sm" variant="outline">
                <Columns3 /> Columns
              </Button>
            </PopoverTrigger>
            <PopoverContent align="end" className="w-80 p-0">
              <SchemaList
                onInsert={(text) => editor.current?.insert(text)}
                tables={tables}
              />
            </PopoverContent>
          </Popover>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                aria-label="Example queries"
                size="icon-sm"
                title="Example queries"
                variant="outline"
              >
                <Lightbulb />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              {examples.map((e) => (
                <DropdownMenuItem
                  key={e.label}
                  onSelect={() => setAndRun(e.sql)}
                >
                  {e.label}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                aria-label="Earlier queries"
                disabled={history.length === 0}
                size="icon-sm"
                title="Earlier queries"
                variant="outline"
              >
                <History />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              align="end"
              className="max-w-[min(90vw,560px)]"
            >
              {history.map((h) => (
                <DropdownMenuItem
                  className="font-ds-mono text-[12px]"
                  key={h}
                  onSelect={() => setAndRun(h)}
                  title={h}
                >
                  {oneLine(h)}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
          {running ? (
            <Button onClick={stop} size="sm" variant="outline">
              <Square /> Stop
            </Button>
          ) : (
            <Button
              disabled={!(db && sql.trim())}
              onClick={runEditor}
              size="sm"
              title="Run the query, or the selected part of it"
            >
              <Play /> Run
              <kbd className="font-ds-mono text-[10.5px] opacity-70">⌘↵</kbd>
            </Button>
          )}
        </div>
      </div>

      {openError ? (
        <div className="flex flex-col items-center gap-3 px-6 py-10 text-center">
          <p className="font-medium text-bad text-sm">
            The query engine could not start
          </p>
          <pre className="max-w-full overflow-auto whitespace-pre-wrap font-ds-mono text-[12px] text-muted-foreground">
            {openError}
          </pre>
          <Button
            onClick={() => setAttempt((n) => n + 1)}
            size="sm"
            variant="outline"
          >
            Try again
          </Button>
        </div>
      ) : null}
      {!openError && db ? (
        <ResultView onCancel={stop} searchHref={searchHref} state={state} />
      ) : null}
      {openError || db ? null : (
        <div className="flex min-h-44 flex-col items-center justify-center gap-2 px-6 py-12 text-center">
          <Eyebrow live>{progressText(progress)}</Eyebrow>
          <p className="max-w-md text-muted-foreground text-sm">
            Queries run in your browser. The first visit downloads the engine
            (about 6 MB); after that it starts from the cache.
          </p>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 border-line border-t bg-bg-subtle px-3.5 py-2 font-ds-mono text-[11px] text-muted-foreground">
        <span className="uppercase tracking-[0.06em]">
          {result ? resultSummary(result) : "\u00a0"}
        </span>
        <span className="flex items-center gap-3">
          {result?.rows.length ? (
            <span className="hidden sm:inline">
              Click a cell to read the whole row
            </span>
          ) : null}
          {built ? (
            <span>
              Built{" "}
              {new Date(built).toLocaleDateString("en-US", {
                day: "numeric",
                month: "short",
                year: "numeric",
              })}
            </span>
          ) : null}
          {isAdmin ? (
            <button
              className="hover:text-foreground hover:underline disabled:opacity-50"
              disabled={rebuilding}
              onClick={rebuild}
              type="button"
            >
              {rebuilding ? "Rebuilding…" : "Rebuild"}
            </button>
          ) : null}
        </span>
      </div>
    </CornerBox>
  );
}
