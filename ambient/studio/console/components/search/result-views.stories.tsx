import type { Meta, StoryObj } from "@storybook/react-vite";
import { useCallback, useMemo, useState } from "react";
import { SWRConfig } from "swr";
import { Chip, Eyebrow } from "@/components/ds";
import { indexPath } from "@/lib/ambient/index-client";
import type { Moment } from "@/lib/ambient/index-types";
import { ResultCard } from "./result-card";
import {
  ResultTile,
  type ResultView,
  sharedMeta,
  VideoGroups,
  ViewSwitch,
} from "./result-views";

// Sample results. Thumbnails come from the engine, so here they are blank.
const moment = (
  videoId: string,
  start: number,
  end: number,
  label: string,
  metadata: Record<string, unknown>,
  i: number
): Moment => ({
  caption: `${label}. A longer caption says what happens across the clip, as the index wrote it.`,
  collection_id: "col_1",
  end,
  label,
  metadata,
  moment_id: `${videoId}@${start}-${end}`,
  score: 0.03 - i * 0.0007,
  start,
  transcript_snippet: null,
  type: "moment",
  video_id: videoId,
  why: { bm25_rank: 1 + ((i * 7) % 19), joint_rank: 1 + ((i * 5) % 17) },
});

const TASK = "Push the T-shaped block onto the T-shaped target.";
const SHORT: Moment[] = [
  ["Blue dot moves toward gray T", 149, 0, 13],
  ["Dot settles against gray edge", 72, 0, 14],
  ["Dot reaches the block's left side", 57, 0, 8],
  ["Gray T rotates and shifts", 26, 0, 15],
  ["Dot pushes shapes to overlap", 111, 0, 9],
  ["Dot passes T, ends bottom right", 33, 0, 12],
  ["Late correction from the right", 149, 13, 22],
].map(([label, ep, start, end], i) =>
  moment(
    `file_ep${ep}`,
    start as number,
    end as number,
    label as string,
    {
      camera: "image",
      dataset: "lerobot/pusht",
      episode_index: ep,
      task: TASK,
    },
    i
  )
);

const VIDEOS: Record<string, [string, number]> = {
  file_k1: ["Sunday meal prep, part 1.mp4", 3120],
  file_k2: ["Weeknight stir-fry.mp4", 1560],
  file_k3: ["Bread baking, full session.mp4", 4380],
};
const LONG: Moment[] = [
  ["file_k1", 312, 340, "Pan placed on front burner"],
  ["file_k3", 3900, 3950, "Tray pulled from the oven"],
  ["file_k1", 905, 950, "Onions go into the pan"],
  ["file_k2", 140, 171, "Wok set on the burner"],
  ["file_k1", 1820, 1876, "Pan moved off the heat"],
  ["file_k2", 1290, 1322, "Wok tipped onto plate"],
  ["file_k1", 2650, 2688, "Pan carried to the sink"],
  ["file_k3", 4210, 4255, "Loaf moved to the rack"],
].map(([id, start, end, label], i) =>
  moment(
    id as string,
    start as number,
    end as number,
    label as string,
    { camera: "head-mounted", name: VIDEOS[id as string][0] },
    i
  )
);

// The length of each long video, as the segments request would give it.
const fallback = Object.fromEntries(
  Object.entries(VIDEOS).map(([id, [, length]]) => [
    indexPath(`files/${encodeURIComponent(id)}/segments`, { level: 0 }),
    { data: [{ end: length, start: 0 }] },
  ])
);

function Results({
  moments,
  view: initial,
  showRank,
}: {
  moments: Moment[];
  view: ResultView;
  showRank: boolean;
}) {
  const [view, setView] = useState(initial);
  const [openId, setOpenId] = useState(moments[0].moment_id);
  const [selected, setSelected] = useState<Map<string, Moment>>(new Map());
  const onOpen = useCallback((m: Moment) => setOpenId(m.moment_id), []);
  const onToggleSelect = useCallback((m: Moment) => {
    setSelected((prev) => {
      const next = new Map(prev);
      if (!next.delete(m.moment_id)) {
        next.set(m.moment_id, m);
      }
      return next;
    });
  }, []);
  const shared = useMemo(() => sharedMeta(moments), [moments]);
  const sharedKeys = useMemo(() => new Set(shared.map(([k]) => k)), [shared]);
  return (
    <SWRConfig value={{ fallback, revalidateOnMount: false }}>
      <div className="flex max-w-[860px] flex-col gap-3 bg-background p-6 text-foreground">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <Eyebrow className="pr-1">All results</Eyebrow>
            {shared.map(([k, v]) => (
              <Chip dashed key={k}>
                {k.replaceAll("_", " ")}: {v}
              </Chip>
            ))}
          </div>
          <ViewSwitch onChange={setView} view={view} />
        </div>
        <div className="border border-line bg-panel">
          {view === "grid" ? (
            <div className="grid grid-cols-[repeat(auto-fill,minmax(170px,1fr))] gap-x-3.5 gap-y-5 p-3.5">
              {moments.map((m, i) => (
                <ResultTile
                  key={m.moment_id}
                  moment={m}
                  onOpen={onOpen}
                  onToggleSelect={onToggleSelect}
                  open={openId === m.moment_id}
                  rank={i + 1}
                  selected={selected.has(m.moment_id)}
                  sharedKeys={sharedKeys}
                  showRank={showRank}
                />
              ))}
            </div>
          ) : view === "video" ? (
            <VideoGroups
              moments={moments}
              onOpen={onOpen}
              onToggleSelect={onToggleSelect}
              openId={openId}
              selected={selected}
              sharedKeys={sharedKeys}
              showRank={showRank}
            />
          ) : (
            moments.map((m, i) => (
              <ResultCard
                key={m.moment_id}
                moment={m}
                onOpen={onOpen}
                onToggleSelect={onToggleSelect}
                open={openId === m.moment_id}
                rank={i + 1}
                selected={selected.has(m.moment_id)}
                sharedKeys={sharedKeys}
                showRank={showRank}
              />
            ))
          )}
        </div>
      </div>
    </SWRConfig>
  );
}

const meta: Meta<typeof Results> = {
  args: { moments: SHORT, showRank: false, view: "grid" },
  component: Results,
  title: "Pages/Search results",
};
export default meta;

type Story = StoryObj<typeof Results>;

export const GridShortClips: Story = {};
export const ByVideoLongVideos: Story = {
  args: { moments: LONG, view: "video" },
};
export const ByVideoShortClips: Story = { args: { view: "video" } };
export const List: Story = { args: { view: "list" } };
export const GridWithRankingDetails: Story = { args: { showRank: true } };
