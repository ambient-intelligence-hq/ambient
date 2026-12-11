// What a query result looks like once it leaves DuckDB, and how its values are
// shown. Everything here is plain data and pure functions, so the grid, the
// exports and the tests share one set of rules.

// How a column's values behave: decides alignment, sorting and the cell look.
export type ValueKind =
  | "integer"
  | "float"
  | "text"
  | "boolean"
  | "time"
  | "date"
  | "list"
  | "struct"
  | "binary"
  | "other";

export interface ResultColumn {
  kind: ValueKind;
  name: string;
  // The SQL type as DuckDB names it (BIGINT, FLOAT[], ...).
  type: string;
}

// A plain value: what a cell holds after `toPlain`.
export type Plain =
  | null
  | boolean
  | number
  | string
  | Plain[]
  | { [key: string]: Plain };

export interface QueryResult {
  columns: ResultColumn[];
  elapsedMs: number;
  rows: Plain[][];
  // More rows matched than were kept.
  truncated: boolean;
}

// One table of a collection, as the engine lists it.
export interface TableFile {
  columns: { name: string; type: string }[];
  file: string;
  note: string | null;
  rows: number;
  size_bytes: number;
  table: string;
}

export interface TablesManifest {
  build_id: string | null;
  built_at: string | null;
  collection_id: string;
  data: TableFile[];
  needs_rebuild: boolean;
}

// Rows kept from one query. Wide results keep fewer, so the page stays
// responsive whatever the shape.
export const MAX_ROWS = 10_000;
const MAX_CELLS = 400_000;
export const rowCap = (columns: number) =>
  Math.max(
    100,
    Math.min(MAX_ROWS, Math.floor(MAX_CELLS / Math.max(1, columns)))
  );

const INT_NAMES: Record<string, string> = {
  Int8: "TINYINT",
  Int16: "SMALLINT",
  Int32: "INTEGER",
  Int64: "BIGINT",
  Uint8: "UTINYINT",
  Uint16: "USMALLINT",
  Uint32: "UINTEGER",
  Uint64: "UBIGINT",
};

const inner = (type: string) =>
  type.slice(type.indexOf("<") + 1, type.lastIndexOf(">"));

// An Arrow type (as apache-arrow prints it: "Int64", "List<Float32>",
// "Timestamp<MICROSECOND>") as a kind and the name DuckDB uses for it.
export function describeType(arrow: string): { kind: ValueKind; type: string } {
  const t = arrow.trim();
  if (t in INT_NAMES) {
    return { kind: "integer", type: INT_NAMES[t] };
  }
  if (/^Float(16|32)$/.test(t)) {
    return { kind: "float", type: "FLOAT" };
  }
  if (t === "Float64") {
    return { kind: "float", type: "DOUBLE" };
  }
  if (/^Decimal/.test(t)) {
    return { kind: "float", type: "DECIMAL" };
  }
  if (/^(Large)?Utf8$/.test(t)) {
    return { kind: "text", type: "VARCHAR" };
  }
  if (t === "Bool") {
    return { kind: "boolean", type: "BOOLEAN" };
  }
  if (/^Date32/.test(t)) {
    return { kind: "date", type: "DATE" };
  }
  if (/^(Timestamp|Date64)/.test(t)) {
    return { kind: "time", type: "TIMESTAMP" };
  }
  if (/^Time(32|64)?/.test(t)) {
    return { kind: "other", type: "TIME" };
  }
  if (/^(Large)?List</.test(t) || /^FixedSizeList/.test(t)) {
    const of = /^FixedSizeList/.test(t)
      ? t.slice(t.indexOf("<") + 1, t.lastIndexOf(">"))
      : inner(t);
    return { kind: "list", type: `${describeType(of).type}[]` };
  }
  if (/^Struct/.test(t)) {
    return { kind: "struct", type: "STRUCT" };
  }
  if (/^Map/.test(t)) {
    return { kind: "struct", type: "MAP" };
  }
  if (/^(Large)?Binary$|^FixedSizeBinary/.test(t)) {
    return { kind: "binary", type: "BLOB" };
  }
  if (/^Dictionary</.test(t)) {
    // "Dictionary<Int32, Utf8>": the values are what matters.
    return describeType(inner(t).split(",").slice(1).join(",") || "Utf8");
  }
  if (t === "Null") {
    return { kind: "other", type: "NULL" };
  }
  if (/^Interval/.test(t)) {
    return { kind: "other", type: "INTERVAL" };
  }
  return { kind: "other", type: t.toUpperCase() };
}

// The kind of a column from DuckDB's own type name ("BIGINT", "FLOAT[]"), as
// the engine lists a table's columns.
export function kindOfSql(type: string): ValueKind {
  const t = type.trim().toUpperCase();
  if (t.endsWith("]")) {
    return "list";
  }
  if (/^(STRUCT|MAP|UNION)/.test(t)) {
    return "struct";
  }
  if (/^INTERVAL|^TIME\b/.test(t)) {
    return "other";
  }
  if (/INT$|^HUGEINT|^UHUGEINT|^INTEGER/.test(t)) {
    return "integer";
  }
  if (/^(FLOAT|DOUBLE|DECIMAL|REAL)/.test(t)) {
    return "float";
  }
  if (/^(VARCHAR|TEXT|UUID|ENUM|CHAR)/.test(t)) {
    return "text";
  }
  if (t === "BOOLEAN") {
    return "boolean";
  }
  if (t === "DATE") {
    return "date";
  }
  if (/^TIMESTAMP/.test(t)) {
    return "time";
  }
  if (t === "BLOB") {
    return "binary";
  }
  return "other";
}

const pad = (n: number, width = 2) => String(n).padStart(width, "0");

function isoDate(ms: number, withTime: boolean): string {
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) {
    return String(ms);
  }
  const day = `${pad(d.getUTCFullYear(), 4)}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
  if (!withTime) {
    return day;
  }
  const time = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
  const ms3 = d.getUTCMilliseconds();
  return `${day} ${time}${ms3 ? `.${pad(ms3, 3)}` : ""}`;
}

const HEX = "0123456789abcdef";
function hex(bytes: Uint8Array, max = 64): string {
  let out = "\\x";
  for (const b of bytes.subarray(0, max)) {
    out += HEX[b >> 4] + HEX[b & 15];
  }
  return bytes.length > max ? `${out}… (${bytes.length} bytes)` : out;
}

// Whatever DuckDB handed back (BigInt, typed arrays, Arrow vectors and rows,
// dates) as plain JSON-safe data. `kind` is the column's, for dates.
export function toPlain(value: unknown, kind: ValueKind = "other"): Plain {
  if (value === null || value === undefined) {
    return null;
  }
  switch (typeof value) {
    case "boolean":
    case "string":
      return value;
    case "number":
      if (kind === "time" || kind === "date") {
        return isoDate(value, kind === "time");
      }
      // NaN and infinities have no JSON form: keep them readable.
      return Number.isFinite(value) ? value : String(value);
    case "bigint":
      if (kind === "time" || kind === "date") {
        return isoDate(Number(value), kind === "time");
      }
      return value >= Number.MIN_SAFE_INTEGER &&
        value <= Number.MAX_SAFE_INTEGER
        ? Number(value)
        : value.toString();
    case "object":
      break;
    default:
      return String(value);
  }
  if (value instanceof Date) {
    return isoDate(value.getTime(), kind !== "date");
  }
  if (value instanceof Uint8Array && kind === "binary") {
    return hex(value);
  }
  if (ArrayBuffer.isView(value)) {
    return Array.from(value as unknown as ArrayLike<number | bigint>, (v) =>
      toPlain(v)
    );
  }
  if (Array.isArray(value)) {
    return value.map((v) => toPlain(v));
  }
  const json = (value as { toJSON?: () => unknown }).toJSON;
  if (typeof json === "function") {
    const out = json.call(value);
    return out === value ? String(value) : toPlain(out);
  }
  if (typeof (value as Iterable<unknown>)[Symbol.iterator] === "function") {
    return Array.from(value as Iterable<unknown>, (v) => toPlain(v));
  }
  const out: { [key: string]: Plain } = {};
  for (const [k, v] of Object.entries(value as object)) {
    out[k] = toPlain(v);
  }
  return out;
}

// A number as people read it: integers whole, others with up to six
// significant digits and no trailing zeros.
export function formatNumber(n: number, kind: ValueKind = "float"): string {
  if (!Number.isFinite(n)) {
    return String(n);
  }
  if (kind === "integer" || Number.isInteger(n)) {
    return String(n);
  }
  const abs = Math.abs(n);
  if (abs !== 0 && (abs < 1e-4 || abs >= 1e12)) {
    return n.toExponential(3).replace(/\.?0+e/, "e");
  }
  return String(Number(n.toPrecision(6)));
}

// A nested value on one line, cut off once it is long enough for a cell.
function inline(value: Plain, budget: number): string {
  if (value === null) {
    return "null";
  }
  if (typeof value === "number") {
    return formatNumber(value);
  }
  if (typeof value !== "object") {
    return String(value);
  }
  if (Array.isArray(value)) {
    const parts: string[] = [];
    let used = 2;
    for (const [i, v] of value.entries()) {
      const s = inline(v, Math.max(8, budget - used));
      if (i > 0 && used + s.length > budget) {
        parts.push(`… ${value.length - i} more`);
        break;
      }
      parts.push(s);
      used += s.length + 2;
    }
    return `[${parts.join(", ")}]`;
  }
  const parts: string[] = [];
  let used = 2;
  const entries = Object.entries(value);
  for (const [i, [k, v]] of entries.entries()) {
    const s = `${k}: ${inline(v, Math.max(8, budget - used))}`;
    if (i > 0 && used + s.length > budget) {
      parts.push(`… ${entries.length - i} more`);
      break;
    }
    parts.push(s);
    used += s.length + 2;
  }
  return `{${parts.join(", ")}}`;
}

// The text a grid cell shows: one line, never longer than `max`.
export function cellText(value: Plain, kind: ValueKind, max = 120): string {
  if (value === null) {
    return "null";
  }
  if (typeof value === "number") {
    return formatNumber(value, kind);
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  if (typeof value === "string") {
    const line = value.replace(/\s+/g, " ");
    return line.length > max ? `${line.slice(0, max - 1)}…` : line;
  }
  return inline(value, max);
}

// The whole value, for the inspector and for copying.
export function fullText(value: Plain): string {
  if (value === null) {
    return "null";
  }
  if (typeof value === "object") {
    return JSON.stringify(value, null, 2);
  }
  return String(value);
}

// A few words on a value's size: "12 items", "340 characters".
export function sizeNote(value: Plain): string | null {
  if (Array.isArray(value)) {
    return `${value.length} ${value.length === 1 ? "item" : "items"}`;
  }
  if (value && typeof value === "object") {
    const n = Object.keys(value).length;
    return `${n} ${n === 1 ? "field" : "fields"}`;
  }
  if (typeof value === "string" && value.length > 80) {
    return `${value.length.toLocaleString("en-US")} characters`;
  }
  return null;
}

// What a column holds across the rows on screen: a few words ("0 to 0.95",
// "206 values", "12% true") and, where it helps, a shape to draw.
export interface ColumnSummary {
  // Counts per bucket from low to high, scaled so the tallest is 1. Numbers only.
  bars: number[] | null;
  // The share of true values, for a boolean column.
  share: number | null;
  text: string;
}

const BUCKETS = 14;
const percent = (part: number, whole: number) => {
  const p = (part / whole) * 100;
  return `${p > 0 && p < 1 ? "<1" : Math.round(p)}%`;
};
const clip = (s: string, max = 22) =>
  s.length > max ? `${s.slice(0, max - 1)}…` : s;

export function summarize(kind: ValueKind, values: Plain[]): ColumnSummary {
  const present = values.filter((v) => v !== null);
  const empty: ColumnSummary = { bars: null, share: null, text: "" };
  if (values.length === 0) {
    return empty;
  }
  if (present.length === 0) {
    return { ...empty, text: "all null" };
  }
  const nulls = values.length - present.length;
  const tail = nulls ? ` · ${percent(nulls, values.length)} null` : "";
  if (kind === "integer" || kind === "float") {
    const nums = present.filter((v): v is number => typeof v === "number");
    if (nums.length === 0) {
      return { ...empty, text: tail.slice(3) };
    }
    let min = nums[0];
    let max = nums[0];
    for (const n of nums) {
      min = Math.min(min, n);
      max = Math.max(max, n);
    }
    if (min === max) {
      return { ...empty, text: `always ${formatNumber(min, kind)}${tail}` };
    }
    const counts = new Array<number>(BUCKETS).fill(0);
    for (const n of nums) {
      counts[
        Math.min(BUCKETS - 1, Math.floor(((n - min) / (max - min)) * BUCKETS))
      ] += 1;
    }
    const top = Math.max(...counts);
    return {
      bars: counts.map((c) => c / top),
      share: null,
      text: `${formatNumber(min, kind)} to ${formatNumber(max, kind)}${tail}`,
    };
  }
  if (kind === "boolean") {
    const yes = present.filter((v) => v === true).length;
    return {
      bars: null,
      share: yes / present.length,
      text: `${percent(yes, present.length)} true${tail}`,
    };
  }
  if (kind === "list") {
    const sizes = present.filter(Array.isArray).map((v) => v.length);
    if (sizes.length === 0) {
      return { ...empty, text: tail.slice(3) };
    }
    const lo = Math.min(...sizes);
    const hi = Math.max(...sizes);
    const text =
      lo === hi
        ? `${lo} ${lo === 1 ? "item" : "items"} each`
        : `${lo} to ${hi} items`;
    return { ...empty, text: `${text}${tail}` };
  }
  if (kind === "text" || kind === "date" || kind === "time") {
    const texts = present.map(String);
    const distinct = new Set(texts);
    if (distinct.size === 1) {
      return { ...empty, text: `always ${clip(texts[0])}${tail}` };
    }
    if (kind !== "text") {
      const sorted = [...distinct].sort();
      const day = (t: string) => t.slice(0, 10);
      return {
        ...empty,
        text: `${day(sorted[0])} to ${day(sorted.at(-1) as string)}${tail}`,
      };
    }
    const text =
      distinct.size === texts.length
        ? "all different"
        : `${distinct.size.toLocaleString("en-US")} values`;
    return { ...empty, text: `${text}${tail}` };
  }
  return { ...empty, text: tail.slice(3) };
}

const NUMERIC: ValueKind[] = ["integer", "float"];
export const alignRight = (kind: ValueKind) => NUMERIC.includes(kind);

// A column's starting width in pixels, from its header and a sample of its
// cells, so short columns stay narrow and long text does not take the screen.
export function columnWidth(
  column: ResultColumn,
  sample: Plain[],
  { min = 72, max = 360 }: { min?: number; max?: number } = {}
): number {
  let chars = Math.max(column.name.length, column.type.length * 0.8);
  for (const v of sample) {
    chars = Math.max(chars, cellText(v, column.kind, 60).length);
  }
  return Math.round(Math.max(min, Math.min(max, chars * 7.4 + 28)));
}

// Order for sorting a column: nulls last whichever way, numbers by value,
// everything else by its text.
export function compare(a: Plain, b: Plain): number {
  if (typeof a === "number" && typeof b === "number") {
    return a - b;
  }
  if (typeof a === "boolean" && typeof b === "boolean") {
    return Number(a) - Number(b);
  }
  const x = typeof a === "object" ? JSON.stringify(a) : String(a);
  const y = typeof b === "object" ? JSON.stringify(b) : String(b);
  return x < y ? -1 : x > y ? 1 : 0;
}

export function sortRows(
  rows: Plain[][],
  column: number,
  direction: "ASC" | "DESC"
): Plain[][] {
  const sign = direction === "ASC" ? 1 : -1;
  return [...rows].sort((r1, r2) => {
    const a = r1[column];
    const b = r2[column];
    if (a === null || b === null) {
      return a === b ? 0 : a === null ? 1 : -1;
    }
    return sign * compare(a, b);
  });
}

function csvCell(value: Plain): string {
  if (value === null) {
    return "";
  }
  const s = typeof value === "object" ? JSON.stringify(value) : String(value);
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

export function toCsv(result: Pick<QueryResult, "columns" | "rows">): string {
  const lines = [result.columns.map((c) => csvCell(c.name)).join(",")];
  for (const row of result.rows) {
    lines.push(row.map(csvCell).join(","));
  }
  return `${lines.join("\n")}\n`;
}

// Rows as objects, for a JSON download. Two columns with one name keep both:
// the later one gets a number.
export function toObjects(
  result: Pick<QueryResult, "columns" | "rows">
): Record<string, Plain>[] {
  const seen = new Map<string, number>();
  const keys = result.columns.map((c) => {
    const n = seen.get(c.name) ?? 0;
    seen.set(c.name, n + 1);
    return n ? `${c.name}_${n + 1}` : c.name;
  });
  return result.rows.map((row) =>
    Object.fromEntries(row.map((v, i) => [keys[i], v]))
  );
}

// The videos a result names: the distinct values of its `video_id` column, in
// order. Empty when there is no such column.
export function videoIds(
  result: Pick<QueryResult, "columns" | "rows">
): string[] {
  const at = result.columns.findIndex((c) => c.name === "video_id");
  if (at < 0) {
    return [];
  }
  const out = new Set<string>();
  for (const row of result.rows) {
    const v = row[at];
    if (typeof v === "string" && v) {
      out.add(v);
    }
  }
  return [...out];
}

export function formatBytes(n: number): string {
  if (n < 1024) {
    return `${n} B`;
  }
  const units = ["KB", "MB", "GB", "TB"];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v >= 100 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

export function formatElapsed(ms: number): string {
  return ms < 1000
    ? `${Math.max(1, Math.round(ms))} ms`
    : `${(ms / 1000).toFixed(2)} s`;
}

// A name as SQL takes it: bare when it is a plain identifier, quoted otherwise.
export const sqlName = (name: string) =>
  /^[a-z_][a-z0-9_]*$/.test(name) ? name : `"${name.replace(/"/g, '""')}"`;

const has = (t: TableFile | undefined, ...names: string[]) =>
  !!t && names.every((n) => t.columns.some((c) => c.name === n));

// Starter queries that fit the tables a collection actually has.
export function exampleQueries(
  tables: TableFile[]
): { label: string; sql: string }[] {
  const by = new Map(tables.map((t) => [t.table, t]));
  const out: { label: string; sql: string }[] = [];
  const frames = by.get("frames");
  const videos = by.get("videos");
  const episodes = by.get("episodes");
  if (has(frames, "episode_index", "next_reward")) {
    out.push({
      label: "Best reward in each episode",
      sql: "SELECT episode_index,\n  count(*) AS frames,\n  round(max(next_reward), 3) AS best_reward,\n  round(arg_max(t, next_reward), 1) AS best_at_s\nFROM frames\nGROUP BY episode_index\nORDER BY best_reward DESC",
    });
  }
  if (
    has(frames, "episode_index", "dataset") &&
    has(videos, "episode_index", "dataset", "video_id")
  ) {
    out.push({
      label: "Frames per video in this collection",
      sql: "SELECT v.video_id, v.episode_index, count(*) AS frames\nFROM frames f\nJOIN videos v USING (dataset, episode_index)\nGROUP BY ALL\nORDER BY frames DESC",
    });
  }
  if (has(episodes, "length")) {
    out.push({
      label: "Longest episodes",
      sql: "SELECT *\nFROM episodes\nORDER BY length DESC\nLIMIT 20",
    });
  }
  if (has(videos, "duration_s")) {
    out.push({
      label: "Videos by length",
      sql: "SELECT video_id, filename, duration_s\nFROM videos\nORDER BY duration_s DESC",
    });
  }
  const [biggest] = [...tables].sort((a, b) => b.rows - a.rows);
  if (biggest) {
    out.push({
      label: `Statistics for every column of ${biggest.table}`,
      sql: `SUMMARIZE ${sqlName(biggest.table)}`,
    });
  }
  return out;
}
