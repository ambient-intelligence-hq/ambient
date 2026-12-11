// Unit tests for how query results are typed, shown, sorted and exported.
// Run: pnpm exec tsx --test lib/tables/values.test.ts
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  cellText,
  columnWidth,
  describeType,
  exampleQueries,
  formatBytes,
  formatElapsed,
  formatNumber,
  fullText,
  kindOfSql,
  type Plain,
  type ResultColumn,
  rowCap,
  sizeNote,
  sortRows,
  sqlName,
  summarize,
  type TableFile,
  toCsv,
  toObjects,
  toPlain,
  videoIds,
} from "./values";

const col = (name: string, arrow: string): ResultColumn => ({
  name,
  ...describeType(arrow),
});

describe("column types", () => {
  it("names Arrow types the way DuckDB does", () => {
    assert.deepEqual(describeType("Int64"), {
      kind: "integer",
      type: "BIGINT",
    });
    assert.deepEqual(describeType("Uint8"), {
      kind: "integer",
      type: "UTINYINT",
    });
    assert.deepEqual(describeType("Float32"), { kind: "float", type: "FLOAT" });
    assert.deepEqual(describeType("Float64"), {
      kind: "float",
      type: "DOUBLE",
    });
    assert.deepEqual(describeType("Utf8"), { kind: "text", type: "VARCHAR" });
    assert.deepEqual(describeType("Bool"), {
      kind: "boolean",
      type: "BOOLEAN",
    });
    assert.deepEqual(describeType("Date32<DAY>"), {
      kind: "date",
      type: "DATE",
    });
    assert.deepEqual(describeType("Date64<MILLISECOND>"), {
      kind: "time",
      type: "TIMESTAMP",
    });
    assert.deepEqual(describeType("Timestamp<MICROSECOND>"), {
      kind: "time",
      type: "TIMESTAMP",
    });
    assert.deepEqual(describeType("Binary"), { kind: "binary", type: "BLOB" });
    assert.deepEqual(describeType("Decimal[10e+2]"), {
      kind: "float",
      type: "DECIMAL",
    });
  });

  it("reads DuckDB's own type names", () => {
    const kinds = (types: string[]) => types.map(kindOfSql);
    assert.deepEqual(kinds(["BIGINT", "INTEGER", "UTINYINT", "HUGEINT"]), [
      "integer",
      "integer",
      "integer",
      "integer",
    ]);
    assert.deepEqual(kinds(["FLOAT", "DOUBLE", "DECIMAL(10,2)"]), [
      "float",
      "float",
      "float",
    ]);
    assert.deepEqual(
      kinds(["VARCHAR", "BOOLEAN", "DATE", "TIMESTAMP WITH TIME ZONE", "BLOB"]),
      ["text", "boolean", "date", "time", "binary"]
    );
    assert.deepEqual(
      kinds([
        "FLOAT[]",
        "VARCHAR[]",
        "STRUCT(a INTEGER)",
        "MAP(VARCHAR, INTEGER)",
      ]),
      ["list", "list", "struct", "struct"]
    );
    assert.deepEqual(kinds(["INTERVAL", "TIME", "BIT"]), [
      "other",
      "other",
      "other",
    ]);
  });

  it("handles nested and unknown types", () => {
    assert.deepEqual(describeType("List<Float32>"), {
      kind: "list",
      type: "FLOAT[]",
    });
    assert.deepEqual(describeType("List<List<Int64>>"), {
      kind: "list",
      type: "BIGINT[][]",
    });
    assert.deepEqual(describeType("FixedSizeList[3]<Float32>"), {
      kind: "list",
      type: "FLOAT[]",
    });
    assert.equal(describeType("Struct<{a:Int32, b:Utf8}>").kind, "struct");
    assert.equal(describeType("Map<{key:Utf8, value:Int32}>").type, "MAP");
    assert.deepEqual(describeType("Dictionary<Int32, Utf8>"), {
      kind: "text",
      type: "VARCHAR",
    });
    assert.deepEqual(describeType("Whatever"), {
      kind: "other",
      type: "WHATEVER",
    });
  });
});

describe("plain values", () => {
  it("keeps simple values and maps missing ones to null", () => {
    assert.equal(toPlain(null), null);
    assert.equal(toPlain(undefined), null);
    assert.equal(toPlain("a"), "a");
    assert.equal(toPlain(true), true);
    assert.equal(toPlain(1.5), 1.5);
    assert.equal(toPlain(Number.NaN), "NaN");
    assert.equal(toPlain(Number.POSITIVE_INFINITY), "Infinity");
  });

  it("keeps big integers exact", () => {
    assert.equal(toPlain(42n), 42);
    assert.equal(toPlain(12345678901234567890n), "12345678901234567890");
  });

  it("writes dates and timestamps as text", () => {
    const ms = Date.UTC(2024, 0, 5, 10, 4, 0);
    assert.equal(toPlain(ms, "date"), "2024-01-05");
    assert.equal(toPlain(ms, "time"), "2024-01-05 10:04:00");
    assert.equal(toPlain(ms + 250, "time"), "2024-01-05 10:04:00.250");
    assert.equal(toPlain(new Date(ms)), "2024-01-05 10:04:00");
  });

  it("unwraps typed arrays, vectors and rows", () => {
    assert.deepEqual(toPlain(new Float32Array([1, 2.5])), [1, 2.5]);
    assert.deepEqual(toPlain(new BigInt64Array([1n, 2n])), [1, 2]);
    assert.deepEqual(
      toPlain({ toJSON: () => ({ a: 1n, b: [new Int32Array([3])] }) }),
      {
        a: 1,
        b: [[3]],
      }
    );
    assert.deepEqual(toPlain(new Set([1, 2])), [1, 2]);
    assert.equal(toPlain(new Uint8Array([0x78, 0xff]), "binary"), "\\x78ff");
    assert.deepEqual(toPlain(new Uint8Array([1, 2]), "list"), [1, 2]);
  });
});

describe("showing values", () => {
  it("formats numbers for reading", () => {
    assert.equal(formatNumber(3, "integer"), "3");
    assert.equal(formatNumber(1 / 3), "0.333333");
    assert.equal(formatNumber(0.1 + 0.2), "0.3");
    assert.equal(formatNumber(1_234_567.891), "1234570");
    assert.equal(formatNumber(0.000_012_34), "1.234e-5");
    assert.equal(formatNumber(2e15), "2000000000000000");
    assert.equal(formatNumber(1.5e13 + 0.5), "1.5e+13");
  });

  it("keeps a cell to one short line", () => {
    assert.equal(cellText(null, "text"), "null");
    assert.equal(cellText(true, "boolean"), "true");
    assert.equal(cellText("a\n  b", "text"), "a b");
    assert.equal(cellText("x".repeat(500), "text").length, 120);
    assert.equal(cellText([1, 2.5, null], "list"), "[1, 2.5, null]");
    assert.equal(cellText({ a: 1, b: [2, 3] }, "struct"), "{a: 1, b: [2, 3]}");
    const long = cellText(
      Array.from({ length: 500 }, (_, i) => i),
      "list",
      40
    );
    assert.ok(long.length < 70, long);
    assert.match(long, /… \d+ more\]$/);
  });

  it("gives the whole value to the inspector", () => {
    assert.equal(fullText(null), "null");
    assert.equal(fullText("abc"), "abc");
    assert.equal(fullText([1, 2]), "[\n  1,\n  2\n]");
    assert.equal(sizeNote([1, 2, 3]), "3 items");
    assert.equal(sizeNote({ a: 1 }), "1 field");
    assert.equal(sizeNote("short"), null);
    assert.equal(sizeNote("x".repeat(400)), "400 characters");
  });

  it("sizes columns from their content, within limits", () => {
    const id = col("id", "Int64");
    assert.equal(columnWidth(id, [1, 2, 3]), 72);
    const text = col("note", "Utf8");
    assert.equal(columnWidth(text, ["x".repeat(900)]), 360);
    const mid = columnWidth(col("video_id", "Utf8"), ["vid_70df05c13f50ab08"]);
    assert.ok(mid > 150 && mid < 220, String(mid));
  });

  it("keeps fewer rows when a result is very wide", () => {
    assert.equal(rowCap(12), 10_000);
    assert.equal(rowCap(400), 1000);
    assert.equal(rowCap(100_000), 100);
  });

  it("formats sizes and times", () => {
    assert.equal(formatBytes(512), "512 B");
    assert.equal(formatBytes(1841), "1.8 KB");
    assert.equal(formatBytes(334_685), "327 KB");
    assert.equal(formatBytes(5 * 1024 * 1024), "5.0 MB");
    assert.equal(formatElapsed(0.2), "1 ms");
    assert.equal(formatElapsed(68.4), "68 ms");
    assert.equal(formatElapsed(2345), "2.35 s");
  });
});

describe("column summaries", () => {
  it("gives numbers a range and a shape", () => {
    const s = summarize("float", [0, 0.5, 1, 1, null]);
    assert.equal(s.text, "0 to 1 · 20% null");
    assert.equal(s.bars?.length, 14);
    assert.equal(Math.max(...(s.bars ?? [])), 1);
    assert.equal(s.bars?.at(-1), 1);
    assert.equal(summarize("integer", [7, 7]).text, "always 7");
    assert.equal(summarize("integer", [7, 7]).bars, null);
  });
  it("gives booleans the share that is true", () => {
    const s = summarize("boolean", [true, false, false, false]);
    assert.equal(s.text, "25% true");
    assert.equal(s.share, 0.25);
    assert.equal(
      summarize("boolean", [...new Array(999).fill(false), true]).text,
      "<1% true"
    );
  });
  it("counts distinct text and spots constants", () => {
    assert.equal(summarize("text", ["a", "b", "a"]).text, "2 values");
    assert.equal(summarize("text", ["a", "b"]).text, "all different");
    assert.equal(
      summarize("text", ["lerobot/pusht", "lerobot/pusht"]).text,
      "always lerobot/pusht"
    );
    assert.equal(
      summarize("date", ["2024-01-05", "2024-01-01"]).text,
      "2024-01-01 to 2024-01-05"
    );
  });
  it("sizes lists and handles empty or all-null columns", () => {
    assert.equal(
      summarize("list", [
        [1, 2],
        [3, 4],
      ]).text,
      "2 items each"
    );
    assert.equal(summarize("list", [[], [1, 2, 3]]).text, "0 to 3 items");
    assert.equal(summarize("text", [null, null]).text, "all null");
    assert.equal(summarize("float", []).text, "");
    assert.equal(summarize("struct", [{ a: 1 }, null]).text, "50% null");
  });
});

describe("sorting", () => {
  const rows: Plain[][] = [
    [2, "b"],
    [null, "a"],
    [10, null],
    [1, "c"],
  ];
  it("sorts numbers by value with nulls last either way", () => {
    assert.deepEqual(
      sortRows(rows, 0, "ASC").map((r) => r[0]),
      [1, 2, 10, null]
    );
    assert.deepEqual(
      sortRows(rows, 0, "DESC").map((r) => r[0]),
      [10, 2, 1, null]
    );
  });
  it("sorts text and leaves the input alone", () => {
    assert.deepEqual(
      sortRows(rows, 1, "ASC").map((r) => r[1]),
      ["a", "b", "c", null]
    );
    assert.equal(rows[0][0], 2);
  });
});

describe("exports", () => {
  const result = {
    columns: [
      col("name", "Utf8"),
      col("v", "List<Int64>"),
      col("name", "Utf8"),
    ],
    rows: [
      ['say "hi", ok', [1, 2], null],
      ["line\nbreak", null, "x"],
    ] as Plain[][],
  };
  it("writes CSV with quoting, empty nulls and nested values as JSON", () => {
    assert.equal(
      toCsv(result),
      'name,v,name\n"say ""hi"", ok","[1,2]",\n"line\nbreak",,x\n'
    );
  });
  it("keeps both of two columns with one name in JSON", () => {
    assert.deepEqual(toObjects(result)[0], {
      name: 'say "hi", ok',
      name_2: null,
      v: [1, 2],
    });
  });
});

describe("videos in a result", () => {
  it("lists distinct video ids in order", () => {
    const r = {
      columns: [col("video_id", "Utf8"), col("n", "Int64")],
      rows: [
        ["vid_b", 1],
        ["vid_a", 2],
        ["vid_b", 3],
        [null, 4],
        ["", 5],
      ] as Plain[][],
    };
    assert.deepEqual(videoIds(r), ["vid_b", "vid_a"]);
  });
  it("is empty without a video_id column", () => {
    assert.deepEqual(
      videoIds({ columns: [col("id", "Utf8")], rows: [["vid_a"]] }),
      []
    );
  });
});

describe("writing SQL", () => {
  it("quotes names only when needed", () => {
    assert.equal(sqlName("next_reward"), "next_reward");
    assert.equal(sqlName("Episode Index"), '"Episode Index"');
    assert.equal(sqlName('a"b'), '"a""b"');
    assert.equal(sqlName("1st"), '"1st"');
  });

  const table = (name: string, columns: string[], rows = 1): TableFile => ({
    columns: columns.map((c) => ({ name: c, type: "VARCHAR" })),
    file: `${name}.parquet`,
    note: null,
    rows,
    size_bytes: 1,
    table: name,
  });

  it("offers only examples the tables can answer", () => {
    const only = exampleQueries([table("videos", ["video_id", "filename"])]);
    assert.deepEqual(
      only.map((e) => e.label),
      ["Statistics for every column of videos"]
    );
    const robot = exampleQueries([
      table(
        "videos",
        ["video_id", "dataset", "episode_index", "duration_s"],
        5
      ),
      table("episodes", ["dataset", "episode_index", "length"], 206),
      table("frames", ["dataset", "episode_index", "next_reward", "t"], 25_650),
    ]).map((e) => e.label);
    assert.ok(robot.includes("Best reward in each episode"));
    assert.ok(robot.includes("Frames per video in this collection"));
    assert.ok(robot.includes("Longest episodes"));
    assert.ok(robot.includes("Statistics for every column of frames"));
  });
});
