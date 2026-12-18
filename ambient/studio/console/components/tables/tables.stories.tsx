import type { Meta, StoryObj } from "@storybook/react-vite";
import { CornerBox } from "@/components/ds";
import {
  describeType,
  type Plain,
  type QueryResult,
  type ResultColumn,
  type TableFile,
} from "@/lib/tables/values";
import { type ResultState, ResultView } from "./result-view";
import { SchemaList, TablePicker } from "./tables-tab";

// The Tables tab's pieces with results of every shape. The query engine is
// not part of these: results are made up here.

const col = (name: string, arrow: string): ResultColumn => ({
  name,
  ...describeType(arrow),
});

const done = (
  columns: ResultColumn[],
  rows: Plain[][],
  extra: Partial<QueryResult> = {}
): ResultState => ({
  result: { columns, elapsedMs: 22, rows, truncated: false, ...extra },
  status: "done",
});

const FRAMES = done(
  [
    col("dataset", "Utf8"),
    col("observation_state", "List<Float32>"),
    col("action", "List<Float32>"),
    col("episode_index", "Int64"),
    col("frame_index", "Int64"),
    col("next_reward", "Float32"),
    col("next_success", "Bool"),
    col("t", "Float32"),
  ],
  Array.from({ length: 100 }, (_, i) => [
    "lerobot/pusht",
    [222 + i * 3.25, 97 - i * 0.5],
    [233 + i * 3, 71 + i],
    0,
    i,
    0.19 + i * 0.004,
    i > 90,
    i / 10,
  ])
);

const VIDEOS = done(
  [
    col("video_id", "Utf8"),
    col("episode_index", "Int64"),
    col("frames", "Int64"),
    col("best_reward", "Float32"),
  ],
  [
    ["vid_70df05c13f50ab08", 3, 159, 0.92],
    ["vid_0457034fa4cbb1e1", 4, 159, 0.909],
    ["vid_4ef724cc7bc2055c", 2, 141, 0.908],
    ["vid_a15083055c7a4f12", 1, 118, 0.9],
    ["vid_e734b94aecb56162", 0, 161, 0.873],
  ]
);

const MIXED = done(
  [
    col("id", "Int64"),
    col("ratio", "Float64"),
    col("nothing", "Int32"),
    col("even", "Bool"),
    col("day", "Date32<DAY>"),
    col("at", "Timestamp<MICROSECOND>"),
    col("nested", "Struct<{a:Int64, b:List<Int64>}>"),
    col("long_text", "Utf8"),
    col("big", "Uint64"),
    col("bytes", "Binary"),
    col("list", "List<Int64>"),
  ],
  Array.from({ length: 40 }, (_, i) => [
    i,
    i / 3,
    null,
    i % 2 === 0,
    `2024-01-${String((i % 28) + 1).padStart(2, "0")}`,
    `2024-01-01 10:${String(i).padStart(2, "0")}:00`,
    { a: i, b: [i, i + 1] },
    "A caption that goes on for a while. ".repeat(12),
    "12345678901234567890",
    "\\x78ff00",
    Array.from({ length: i }, (_unused, k) => k),
  ])
);

const WIDE = done(
  Array.from({ length: 300 }, (_, i) => col(i === 0 ? "r" : `k_${i}`, "Int64")),
  Array.from({ length: 5 }, (_, r) =>
    Array.from({ length: 300 }, (_unused, c) => (c === 0 ? r : (r * c) % 11))
  )
);

const MANY = done(
  [col("index", "Int64"), col("next_reward", "Float32"), col("task", "Utf8")],
  Array.from({ length: 10_000 }, (_, i) => [
    i,
    Math.round(Math.sin(i / 50) ** 2 * 1000) / 1000,
    "Push the T-shaped block onto the T-shaped target.",
  ]),
  { elapsedMs: 68, truncated: true }
);

const TABLES: TableFile[] = [
  {
    columns: [
      { name: "video_id", type: "VARCHAR" },
      { name: "filename", type: "VARCHAR" },
      { name: "duration_s", type: "DOUBLE" },
      { name: "task", type: "VARCHAR" },
      { name: "episode_index", type: "BIGINT" },
    ],
    file: "videos.parquet",
    note: "One row per video in this collection, with its metadata. video_id is what search and frame tools take.",
    rows: 5,
    size_bytes: 1841,
    table: "videos",
  },
  {
    columns: [
      { name: "dataset", type: "VARCHAR" },
      { name: "episode_index", type: "BIGINT" },
      { name: "length", type: "BIGINT" },
    ],
    file: "episodes.parquet",
    note: "One row per episode, as the dataset describes it.",
    rows: 206,
    size_bytes: 2767,
    table: "episodes",
  },
  {
    columns: [
      { name: "observation_state", type: "FLOAT[]" },
      { name: "action", type: "FLOAT[]" },
      { name: "episode_index", type: "BIGINT" },
      { name: "next_reward", type: "FLOAT" },
      { name: "next_success", type: "BOOLEAN" },
      { name: "t", type: "FLOAT" },
    ],
    file: "frames.parquet",
    note: "One row per recorded frame. t is seconds from the start of the episode.",
    rows: 25_650,
    size_bytes: 334_685,
    table: "frames",
  },
];

const searchHref = (ids: string[]) => `/search?videos=${ids.join(",")}`;

const meta: Meta<typeof ResultView> = {
  component: ResultView,
  decorators: [
    (Story) => (
      <div className="max-w-5xl p-6">
        <CornerBox>
          <Story />
        </CornerBox>
      </div>
    ),
  ],
  title: "Tables/Result",
};
export default meta;
type Story = StoryObj<typeof ResultView>;

export const Idle: Story = { args: { state: { status: "idle" } } };
export const Running: Story = {
  args: {
    onCancel: () => undefined,
    state: { sql: "SELECT 1", status: "running" },
  },
};
export const Failed: Story = {
  args: {
    state: {
      message:
        'Binder Error: Referenced column "nope" not found in FROM clause!\nCandidate bindings: "episode_index"\n\nLINE 1: SELECT nope FROM videos\n               ^',
      status: "error",
    },
  },
};
export const NoRows: Story = {
  args: {
    state: done([col("video_id", "Utf8"), col("duration_s", "Float64")], []),
  },
};
export const StatementDone: Story = { args: { state: done([], []) } };
export const OneValue: Story = {
  args: { state: done([col("count_star()", "Int64")], [[25_650]]) },
};
export const VideosToSearch: Story = { args: { searchHref, state: VIDEOS } };
export const FramesWithLists: Story = { args: { state: FRAMES } };
export const EveryType: Story = { args: { state: MIXED } };
export const ThreeHundredColumns: Story = { args: { state: WIDE } };
export const TenThousandRowsCut: Story = { args: { state: MANY } };

export const Tables: StoryObj = {
  decorators: [],
  render: () => (
    <div className="flex max-w-xl flex-col gap-6 p-6">
      <TablePicker active="frames" onPick={() => undefined} tables={TABLES} />
      <div className="w-80 rounded-md border border-line bg-panel">
        <SchemaList onInsert={() => undefined} tables={TABLES} />
      </div>
    </div>
  ),
};
