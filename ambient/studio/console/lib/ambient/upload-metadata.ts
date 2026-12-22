// Per-video metadata for an upload, from a file picked alongside the videos:
// JSON Lines (one object per line), a JSON array or object, or a CSV with a
// header row. Each record names its video in a "file" column (or "filename",
// "name", "video", "path"); its other fields become that video's metadata,
// as an import's would.

export type MetadataValue = string | number | boolean;
export type VideoMetadata = Record<string, MetadataValue>;

export interface MetadataSheet {
  // The file it came from, for the list of picked files.
  name: string;
  // Metadata by video file name.
  byFile: Map<string, VideoMetadata>;
  // The fields found, in first-seen order.
  fields: string[];
  // Lines or rows that could not be read, with why.
  problems: string[];
}

const KEY_COLUMNS = ["file", "filename", "file_name", "name", "video", "path"];
// More than this many fields, or longer values, is not metadata.
const MAX_FIELDS = 50;
const MAX_VALUE_CHARS = 500;

export const isMetadataFile = (name: string) =>
  /\.(jsonl|ndjson|json|csv)$/i.test(name);

const baseName = (s: string) => s.split(/[\\/]/).pop() ?? s;
const stem = (s: string) => baseName(s).replace(/\.[^.]+$/, "").toLowerCase();

function keyOf(rec: Record<string, unknown>): string | null {
  for (const k of KEY_COLUMNS) {
    const v = rec[k];
    if (typeof v === "string" && v.trim()) {
      return v.trim();
    }
  }
  return null;
}

// Scalars only: a list or an object is not a field a filter can use.
function clean(rec: Record<string, unknown>, key: string): VideoMetadata {
  const out: VideoMetadata = {};
  for (const [k, v] of Object.entries(rec)) {
    if (KEY_COLUMNS.includes(k) && v === key) {
      continue;
    }
    if (Object.keys(out).length >= MAX_FIELDS) {
      break;
    }
    if (typeof v === "string") {
      if (v.trim()) {
        out[k] = v.trim().slice(0, MAX_VALUE_CHARS);
      }
    } else if (typeof v === "number" && Number.isFinite(v)) {
      out[k] = v;
    } else if (typeof v === "boolean") {
      out[k] = v;
    }
  }
  return out;
}

// RFC 4180-ish: quoted fields, doubled quotes, commas and newlines in quotes.
function csvRows(text: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let cell = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const c = text[i];
    if (quoted) {
      if (c === '"' && text[i + 1] === '"') {
        cell += '"';
        i += 1;
      } else if (c === '"') {
        quoted = false;
      } else {
        cell += c;
      }
    } else if (c === '"') {
      quoted = true;
    } else if (c === ",") {
      row.push(cell);
      cell = "";
    } else if (c === "\n" || c === "\r") {
      if (c === "\r" && text[i + 1] === "\n") {
        i += 1;
      }
      row.push(cell);
      rows.push(row);
      row = [];
      cell = "";
    } else {
      cell += c;
    }
  }
  if (cell || row.length) {
    row.push(cell);
    rows.push(row);
  }
  return rows.filter((r) => r.some((c) => c.trim()));
}

// A CSV cell that is a plain number or true/false is kept as one. A number
// written with leading zeros ("001", "0042") is an ID: it stays text, as
// written, so different IDs don't collapse into the same number.
function csvValue(s: string): MetadataValue {
  const t = s.trim();
  if (/^-?\d+(\.\d+)?$/.test(t) && t.length < 16 && !/^-?0\d/.test(t)) {
    return Number(t);
  }
  if (/^(true|false)$/i.test(t)) {
    return t.toLowerCase() === "true";
  }
  return t;
}

function records(
  name: string,
  text: string,
  problems: string[]
): Record<string, unknown>[] {
  if (/\.csv$/i.test(name)) {
    const [head, ...rest] = csvRows(text);
    if (!head) {
      return [];
    }
    const cols = head.map((c) => c.trim());
    return rest.map((r) =>
      Object.fromEntries(cols.map((c, i) => [c, csvValue(r[i] ?? "")]))
    );
  }
  const trimmed = text.trim();
  if (/\.json$/i.test(name) || trimmed.startsWith("[")) {
    try {
      const data = JSON.parse(trimmed);
      if (Array.isArray(data)) {
        return data.filter((d) => d && typeof d === "object");
      }
      if (data && typeof data === "object") {
        // { "<file name>": { ...fields } }
        return Object.entries(data)
          .filter(([, v]) => v && typeof v === "object" && !Array.isArray(v))
          .map(([k, v]) => ({ file: k, ...(v as object) }));
      }
    } catch (e) {
      problems.push(`${name}: not valid JSON (${(e as Error).message})`);
    }
    return [];
  }
  const out: Record<string, unknown>[] = [];
  trimmed.split(/\r?\n/).forEach((line, i) => {
    if (!line.trim()) {
      return;
    }
    try {
      const v = JSON.parse(line);
      if (v && typeof v === "object" && !Array.isArray(v)) {
        out.push(v);
      } else {
        problems.push(`line ${i + 1}: not an object`);
      }
    } catch {
      problems.push(`line ${i + 1}: not valid JSON`);
    }
  });
  return out;
}

export function parseMetadata(name: string, text: string): MetadataSheet {
  const problems: string[] = [];
  const byFile = new Map<string, VideoMetadata>();
  const fields: string[] = [];
  // Where each file name came from, to tell two folders' same-named files apart.
  const seen = new Map<string, { key: string; meta: string }>();
  const ambiguous = new Set<string>();
  // Excel and other Windows tools start UTF-8 files with a byte-order mark,
  // which would otherwise become part of the first column's name.
  for (const rec of records(name, text.replace(/^﻿/, ""), problems)) {
    const key = keyOf(rec);
    if (!key) {
      problems.push(
        `a record has no ${KEY_COLUMNS.slice(0, 2).join(" or ")} column naming its video`
      );
      continue;
    }
    const meta = clean(rec, key);
    const base = baseName(key);
    const sig = JSON.stringify(meta);
    const before = seen.get(base);
    if (before && before.meta !== sig) {
      // An uploaded file carries only its name, not its folder, so there is no
      // telling which record is meant: use neither, and say so.
      if (!ambiguous.has(base)) {
        problems.push(
          `${before.key} and ${key} are both named ${base}, with different fields: neither is used`
        );
      }
      ambiguous.add(base);
      byFile.delete(base);
      continue;
    }
    seen.set(base, { key, meta: sig });
    if (ambiguous.has(base)) {
      continue;
    }
    byFile.set(base, meta);
    for (const f of Object.keys(meta)) {
      if (!fields.includes(f)) {
        fields.push(f);
      }
    }
  }
  return { byFile, fields, name, problems };
}

// The metadata for one picked video: by exact file name, then by name without
// extension (a sheet written for the originals still fits re-encoded copies).
export function metadataFor(
  sheet: MetadataSheet | null,
  fileName: string
): VideoMetadata | null {
  if (!sheet) {
    return null;
  }
  const exact = sheet.byFile.get(baseName(fileName));
  if (exact) {
    return exact;
  }
  const want = stem(fileName);
  for (const [k, v] of sheet.byFile) {
    if (stem(k) === want) {
      return v;
    }
  }
  return null;
}
