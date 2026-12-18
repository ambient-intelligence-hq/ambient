"use client";

// DuckDB in the browser, for a collection's Tables tab. The engine hands out
// each table as a Parquet file; this loads them into a DuckDB that runs in a
// Web Worker on the visitor's machine, so the SQL they write never reaches a
// server. One engine per page, started the first time it is needed (the
// download is about 6 MB, cached by the browser afterwards).

import type { AsyncDuckDB, AsyncDuckDBConnection } from "@duckdb/duckdb-wasm";
import {
  describeType,
  type Plain,
  type QueryResult,
  type ResultColumn,
  rowCap,
  sqlName,
  type TableFile,
  type TablesManifest,
  toPlain,
} from "./values";

const BASE = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

// Tables up to this size are copied into memory once, so later queries make no
// requests. Larger ones stay as views and DuckDB fetches the byte ranges a
// query needs.
const IN_MEMORY_BYTES = 32 * 1024 * 1024;

export const tableFileUrl = (
  collectionId: string,
  file: string,
  buildId: string | null
) =>
  `${BASE}/api/ambient/index/collections/${encodeURIComponent(collectionId)}/tables/files/${encodeURIComponent(file)}${buildId ? `?build=${encodeURIComponent(buildId)}` : ""}`;

let engine: Promise<AsyncDuckDB> | null = null;

function startEngine(): Promise<AsyncDuckDB> {
  if (!engine) {
    engine = (async () => {
      const duckdb = await import("@duckdb/duckdb-wasm");
      // The bundler hands back the two files' addresses, which may be
      // relative to the site: a worker started from a blob needs them whole.
      const here = window.location.href;
      const wasm = new URL(
        new URL("@duckdb/duckdb-wasm/dist/duckdb-eh.wasm", import.meta.url),
        here
      ).href;
      const script = new URL(
        new URL(
          "@duckdb/duckdb-wasm/dist/duckdb-browser-eh.worker.js",
          import.meta.url
        ),
        here
      ).href;
      // Started through a blob so it also works when static files are served
      // from another origin (an asset prefix).
      const blob = URL.createObjectURL(
        new Blob([`importScripts(${JSON.stringify(script)});`], {
          type: "text/javascript",
        })
      );
      const worker = new Worker(blob);
      const db = new duckdb.AsyncDuckDB(new duckdb.VoidLogger(), worker);
      // A worker that cannot load its script never answers: fail instead of
      // waiting for ever.
      const broken = new Promise<never>((_, reject) => {
        worker.addEventListener(
          "error",
          (e) =>
            reject(new Error(e.message || "the query engine failed to load")),
          { once: true }
        );
      });
      try {
        await Promise.race([db.instantiate(wasm), broken]);
      } catch (e) {
        worker.terminate();
        throw e;
      } finally {
        URL.revokeObjectURL(blob);
      }
      await db.open({
        query: { castDecimalToDouble: true, castTimestampToDate: true },
      });
      return db;
    })();
    // A failed start (offline, blocked download) can be tried again.
    engine.catch(() => {
      engine = null;
    });
  }
  return engine;
}

export interface OpenTables {
  // Stops the query that is running, if any.
  cancel: () => Promise<void>;
  close: () => Promise<void>;
  run: (sql: string) => Promise<QueryResult>;
}

export type OpenProgress =
  | { step: "engine" }
  | { step: "table"; table: string; done: number; of: number };

// Load a collection's tables and return something that runs SQL over them.
export async function openTables(
  manifest: TablesManifest,
  onProgress: (p: OpenProgress) => void = () => undefined
): Promise<OpenTables> {
  onProgress({ step: "engine" });
  const db = await startEngine();
  const conn: AsyncDuckDBConnection = await db.connect();
  // Each collection gets a schema of its own, so tables of one never show up
  // under another when both have been opened on this page.
  const schema = `c_${manifest.collection_id.replace(/[^A-Za-z0-9_]/g, "_")}_${(manifest.build_id ?? "x").replace(/[^A-Za-z0-9_]/g, "_")}`;
  await conn.query(`CREATE SCHEMA IF NOT EXISTS ${sqlName(schema)}`);
  await conn.query(`USE ${sqlName(schema)}`);
  const have = new Set(
    (
      await conn.query(
        `SELECT table_name FROM information_schema.tables WHERE table_schema = '${schema}'`
      )
    )
      .toArray()
      .map((r) => String(r.table_name))
  );
  for (const [i, t] of manifest.data.entries()) {
    onProgress({
      done: i,
      of: manifest.data.length,
      step: "table",
      table: t.table,
    });
    if (have.has(t.table)) {
      continue;
    }
    // One at a time, so the progress line can name the table being read.
    // biome-ignore lint/performance/noAwaitInLoops: sequential on purpose
    await loadTable(conn, manifest, t);
  }
  return {
    cancel: async () => {
      await conn.cancelSent().catch(() => false);
    },
    close: () => conn.close(),
    run: (sql) => runQuery(conn, sql),
  };
}

async function loadTable(
  conn: AsyncDuckDBConnection,
  manifest: TablesManifest,
  t: TableFile
): Promise<void> {
  const url = new URL(
    tableFileUrl(manifest.collection_id, t.file, manifest.build_id),
    window.location.href
  ).href.replace(/'/g, "''");
  const as = t.size_bytes <= IN_MEMORY_BYTES ? "TABLE" : "VIEW";
  await conn.query(
    `CREATE ${as} ${sqlName(t.table)} AS SELECT * FROM read_parquet('${url}')`
  );
}

async function runQuery(
  conn: AsyncDuckDBConnection,
  sql: string
): Promise<QueryResult> {
  const started = performance.now();
  const reader = await conn.send(sql);
  let columns: ResultColumn[] | null = null;
  const rows: Plain[][] = [];
  let cap = 0;
  let truncated = false;
  for await (const batch of reader) {
    if (!columns) {
      columns = batch.schema.fields.map((f) => ({
        name: f.name,
        ...describeType(String(f.type)),
      }));
      cap = rowCap(columns.length);
    }
    const vectors = columns.map((_, c) => batch.getChildAt(c));
    for (let r = 0; r < batch.numRows; r += 1) {
      if (rows.length >= cap) {
        truncated = true;
        break;
      }
      rows.push(columns.map((col, c) => toPlain(vectors[c]?.get(r), col.kind)));
    }
    if (truncated) {
      await conn.cancelSent().catch(() => false);
      break;
    }
  }
  // A statement that only changes something (CREATE VIEW, ...) answers with
  // an empty "Count" column: that is "done", not a table with no rows.
  if (
    rows.length === 0 &&
    columns?.length === 1 &&
    columns[0].name === "Count"
  ) {
    columns = [];
  }
  return {
    columns: columns ?? [],
    elapsedMs: performance.now() - started,
    rows,
    truncated,
  };
}

// DuckDB's messages start with the error class twice over ("Error: Binder
// Error: ..."): keep the part a person needs.
export function queryErrorText(e: unknown): string {
  const text = e instanceof Error ? e.message : String(e);
  return text.replace(/^(Error:\s*)+/, "").trim() || "The query failed.";
}
