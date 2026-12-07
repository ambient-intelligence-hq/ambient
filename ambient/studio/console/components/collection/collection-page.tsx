"use client";

import { RotateCcwIcon, SearchIcon, XIcon } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  type ChangeEvent,
  type FormEvent,
  useCallback,
  useEffect,
  useState,
} from "react";
import { toast } from "sonner";
import useSWR from "swr";
import {
  embeddingLabel,
  formatDuration,
  importSource,
  plural,
  segmenterLabel,
} from "@/components/library/labels";
import { PageHeader } from "@/components/library/page-header";
import { StatusPill } from "@/components/library/status-pill";
import { contentPath, fmtTime } from "@/components/search/clip";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { indexApi, indexFetcher, indexPath } from "@/lib/ambient/index-client";
import type {
  Collection,
  CollectionVideo,
  CollectionVideosPage,
  ImportRecord,
} from "@/lib/ambient/index-types";
import { errorText, StageChips, VideoStatusPill } from "./stages";
import { VideoSheet } from "./video-sheet";

const PAGE = 50;
const STATUSES = [
  { label: "All statuses", value: "all" },
  { label: "Failed", value: "failed" },
  { label: "Indexing", value: "indexing" },
  { label: "Indexed", value: "ready" },
] as const;
type Tab = "videos" | "recipe" | "imports";

// A collection: indexing progress, every video with its stage status and
// errors (retry from here), its recipe and its imports. Filters live in the URL
// so "Review failures" on the Library lands on ?status=failed.
export function CollectionPage({ id }: { id: string }) {
  const router = useRouter();
  const pathname = usePathname();
  const sp = useSearchParams();
  const status = sp.get("status") ?? "all";
  const camera = sp.get("camera") ?? "all";
  const q = sp.get("q") ?? "";
  const tab = (sp.get("tab") as Tab) || "videos";
  const setQuery = useCallback(
    (next: Record<string, string | null>) => {
      const params = new URLSearchParams(sp.toString());
      for (const [k, v] of Object.entries(next)) {
        if (
          v === null ||
          v === "" ||
          v === "all" ||
          (k === "tab" && v === "videos")
        ) {
          params.delete(k);
        } else {
          params.set(k, v);
        }
      }
      const s = params.toString();
      router.replace(s ? `${pathname}?${s}` : pathname, { scroll: false });
    },
    [pathname, router, sp]
  );

  const collection = useSWR<Collection>(
    indexPath(`collections/${encodeURIComponent(id)}`),
    indexFetcher,
    {
      refreshInterval: (latest) =>
        latest && latest.counts.pending > 0 ? 4000 : 0,
    }
  );
  const c = collection.data;
  const indexing = (c?.counts.pending ?? 0) > 0;

  const [limit, setLimit] = useState(PAGE);
  // A filter change starts again from the first page.
  // biome-ignore lint/correctness/useExhaustiveDependencies: the filters are the trigger
  useEffect(() => setLimit(PAGE), [status, camera, q]);
  const videos = useSWR<CollectionVideosPage>(
    indexPath(`collections/${encodeURIComponent(id)}/videos`, {
      index_status: status === "all" ? undefined : status,
      limit,
      "meta.camera": camera === "all" ? undefined : camera,
      q: q || undefined,
      sort: "name",
    }),
    indexFetcher,
    { keepPreviousData: true, refreshInterval: indexing ? 4000 : 0 }
  );
  const rows = videos.data?.data ?? [];
  const cameras = videos.data?.facets.camera?.values.map((x) => x.value) ?? [];

  const imports = useSWR<{ data: ImportRecord[] }>(
    indexPath("imports"),
    indexFetcher,
    { refreshInterval: indexing ? 5000 : 0 }
  );
  const mine = (imports.data?.data ?? []).filter(
    (i) => i.collection_id === c?.id && i.status !== "estimated"
  );
  const running = mine.find((i) => i.status === "running");

  const [openId, setOpenId] = useState<string | null>(null);
  const open = rows.find((v) => v.video_id === openId) ?? null;
  const [retrying, setRetrying] = useState(false);
  const refresh = useCallback(async () => {
    await Promise.all([collection.mutate(), videos.mutate()]);
  }, [collection, videos]);

  const retry = useCallback(
    async (fileIds: string[]) => {
      if (!c || fileIds.length === 0) {
        return;
      }
      setRetrying(true);
      try {
        const r = await indexApi.reindex(c.id, fileIds);
        toast.success(`${plural(r.queued, "video")} queued to index again`);
        await refresh();
      } catch (e) {
        toast.error((e as Error).message);
      } finally {
        setRetrying(false);
      }
    },
    [c, refresh]
  );
  const retryFailed = useCallback(async () => {
    if (!c) {
      return;
    }
    const failed = await indexApi.videos(c.id, { index_status: "failed" });
    await retry(failed.data.map((v) => v.video_id));
  }, [c, retry]);
  const cancelImport = useCallback(async () => {
    if (!running) {
      return;
    }
    try {
      await indexApi.cancelImport(running.id);
      toast.success("Import cancelled. Videos already queued still finish.");
      await imports.mutate();
    } catch (e) {
      toast.error((e as Error).message);
    }
  }, [imports, running]);

  if (collection.error) {
    return (
      <Shell>
        <PageHeader
          breadcrumb={<Link href="/library">Library</Link>}
          title="Collection"
        />
        <Card className="items-center gap-2 px-6 py-14 text-center">
          <p className="font-medium">Couldn’t load this collection</p>
          <p className="max-w-md text-muted-foreground text-sm">
            {(collection.error as Error).message}
          </p>
        </Card>
      </Shell>
    );
  }

  return (
    <Shell>
      <PageHeader
        actions={
          <>
            <Button asChild className="h-10 rounded-xl px-4" variant="outline">
              <Link href={`/library/new?collection=${encodeURIComponent(id)}`}>
                Add videos
              </Link>
            </Button>
            <Disabled hint="Collection chats are the next step" primary>
              Ask the agent
            </Disabled>
          </>
        }
        breadcrumb={
          <>
            <Link className="hover:text-foreground" href="/library">
              Library
            </Link>{" "}
            / {c?.name ?? "…"}
          </>
        }
        title={c?.name ?? "Collection"}
      />

      <Tabs onValueChange={(v) => setQuery({ tab: v })} value={tab}>
        <TabsList>
          <TabsTrigger value="videos">Videos</TabsTrigger>
          <Link
            className="-mb-px inline-flex h-10 items-center border-transparent border-b-2 px-3 font-medium text-muted-foreground text-sm hover:text-foreground"
            href={`/search?collection=${encodeURIComponent(id)}`}
          >
            Search
          </Link>
          <TabsTrigger value="recipe">Recipe</TabsTrigger>
          <TabsTrigger value="imports">Imports</TabsTrigger>
        </TabsList>

        <TabsContent className="flex flex-col gap-5" value="videos">
          {c ? (
            <ProgressCard
              cancelImport={running ? cancelImport : undefined}
              collection={c}
              onRetryFailed={retryFailed}
              retrying={retrying}
            />
          ) : (
            <Skeleton className="h-28 rounded-2xl" />
          )}

          <div className="flex flex-wrap items-start gap-5">
            <section
              aria-label="Videos"
              className="flex min-w-0 flex-[999_1_560px] flex-col gap-3"
            >
              <div className="flex flex-wrap gap-2">
                <TextFilter onSubmit={(v) => setQuery({ q: v })} value={q} />
                <Select
                  onValueChange={(v) => setQuery({ status: v })}
                  value={status}
                >
                  <SelectTrigger
                    aria-label="Status"
                    className="h-10! rounded-xl bg-card"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {STATUSES.map((s) => (
                      <SelectItem key={s.value} value={s.value}>
                        {s.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {cameras.length > 1 ? (
                  <Select
                    onValueChange={(v) => setQuery({ camera: v })}
                    value={camera}
                  >
                    <SelectTrigger
                      aria-label="Camera"
                      className="h-10! rounded-xl bg-card"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="all">Any camera</SelectItem>
                      {cameras.map((cam) => (
                        <SelectItem key={cam} value={cam}>
                          {cam}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : null}
                {status !== "all" || camera !== "all" || q ? (
                  <Button
                    className="h-10 rounded-xl"
                    onClick={() =>
                      setQuery({ camera: null, q: null, status: null })
                    }
                    variant="ghost"
                  >
                    <XIcon />
                    Clear filters
                  </Button>
                ) : null}
              </div>

              <VideosTable
                loading={videos.isLoading}
                onOpen={(v) => setOpenId(v.video_id)}
                onRetry={(v) => retry([v.video_id])}
                retrying={retrying}
                rows={rows}
              />
              <div className="flex flex-wrap items-center justify-between gap-2 text-muted-foreground text-xs">
                <span>
                  {videos.data
                    ? `Showing ${rows.length} of ${plural(videos.data.total, "video")}. Click a video to see its segments, captions and errors.`
                    : null}
                </span>
                {videos.data?.has_more ? (
                  <Button
                    className="h-9 rounded-lg"
                    onClick={() => setLimit((n) => n + PAGE)}
                    variant="outline"
                  >
                    Show more
                  </Button>
                ) : null}
              </div>
            </section>

            <aside className="flex min-w-0 flex-[1_1_280px] flex-col gap-4 lg:max-w-[340px]">
              {c ? (
                <RecipeCard
                  collection={c}
                  onEdit={() => setQuery({ tab: "recipe" })}
                />
              ) : null}
              {c?.stage_timings && c.stage_timings.videos > 0 ? (
                <TimingsCard timings={c.stage_timings} />
              ) : null}
            </aside>
          </div>
        </TabsContent>

        <TabsContent value="recipe">
          {c ? (
            <RecipeDetails collection={c} />
          ) : (
            <Skeleton className="h-64 rounded-2xl" />
          )}
        </TabsContent>

        <TabsContent value="imports">
          <ImportsList imports={mine} />
        </TabsContent>
      </Tabs>

      <VideoSheet
        onClose={() => setOpenId(null)}
        onRetry={(v) => retry([v.video_id])}
        retrying={retrying}
        video={open}
      />
    </Shell>
  );
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-5 px-4 pt-7 pb-10 md:px-9">
      {children}
    </div>
  );
}

// A button for an action whose screen isn't built yet: shown, disabled, explained.
function Disabled({
  children,
  hint,
  primary,
}: {
  children: React.ReactNode;
  hint: string;
  primary?: boolean;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="flex">
          <Button
            className="h-10 rounded-xl px-4"
            disabled
            variant={primary ? "default" : "outline"}
          >
            {children}
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent>{hint}</TooltipContent>
    </Tooltip>
  );
}

function ProgressCard({
  collection: c,
  onRetryFailed,
  retrying,
  cancelImport,
}: {
  collection: Collection;
  onRetryFailed: () => void;
  retrying: boolean;
  cancelImport?: () => void;
}) {
  const { files, indexed, failed, pending } = c.counts;
  const pct = (n: number) => `${(100 * n) / Math.max(1, files)}%`;
  const title =
    files === 0
      ? "No videos yet"
      : pending > 0
        ? `Indexing ${indexed + failed} of ${plural(files, "video")}`
        : failed > 0
          ? `${indexed} of ${plural(files, "video")} indexed, ${failed} failed`
          : `All ${plural(files, "video")} indexed`;
  const note =
    pending > 0
      ? `Search and the agent already cover the ${indexed} finished videos.`
      : failed > 0
        ? "Failed videos are left out of search until they index."
        : `${formatDuration(c.counts.duration_s)} of footage is searchable.`;
  return (
    <Card className="gap-3 px-5 py-4">
      <div className="flex flex-wrap items-center gap-x-6 gap-y-1">
        <h2 className="font-semibold text-base">{title}</h2>
        <p className="text-muted-foreground text-sm">{note}</p>
        {cancelImport ? (
          <Button
            className="ml-auto h-9 rounded-lg"
            onClick={cancelImport}
            size="sm"
            variant="outline"
          >
            Cancel import
          </Button>
        ) : null}
      </div>
      {files > 0 ? (
        <div
          aria-label={`${indexed} indexed, ${pending} indexing, ${failed} failed`}
          className="flex h-2 overflow-hidden rounded-full bg-muted"
          role="img"
        >
          <div
            className="bg-emerald-600 dark:bg-emerald-400"
            style={{ width: pct(indexed) }}
          />
          <div
            className="bg-blue-600 dark:bg-blue-400"
            style={{ width: pct(pending) }}
          />
          <div className="bg-orange-500" style={{ width: pct(failed) }} />
        </div>
      ) : null}
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1 text-sm">
        <Count
          n={indexed}
          tone="text-emerald-700 dark:text-emerald-400"
          word="indexed"
        />
        {pending > 0 ? (
          <Count
            n={pending}
            tone="text-blue-700 dark:text-blue-400"
            word="indexing or queued"
          />
        ) : null}
        {failed > 0 ? (
          <span className="inline-flex items-center gap-2">
            <Count
              n={failed}
              tone="text-orange-700 dark:text-orange-400"
              word="failed"
            />
            <Button
              className="h-8 rounded-lg px-2.5"
              disabled={retrying}
              onClick={onRetryFailed}
              size="sm"
              variant="outline"
            >
              <RotateCcwIcon />
              Retry failed
            </Button>
          </span>
        ) : null}
      </div>
    </Card>
  );
}

function Count({ n, word, tone }: { n: number; word: string; tone: string }) {
  return (
    <span>
      <b className="font-semibold tabular-nums">{n.toLocaleString()}</b>{" "}
      <span className={tone}>{word}</span>
    </span>
  );
}

function VideosTable({
  rows,
  loading,
  retrying,
  onOpen,
  onRetry,
}: {
  rows: CollectionVideo[];
  loading: boolean;
  retrying: boolean;
  onOpen: (v: CollectionVideo) => void;
  onRetry: (v: CollectionVideo) => void;
}) {
  if (loading && rows.length === 0) {
    return <Skeleton className="h-96 rounded-2xl" />;
  }
  if (rows.length === 0) {
    return (
      <Card className="items-center px-6 py-12 text-center text-muted-foreground text-sm">
        No videos match these filters.
      </Card>
    );
  }
  return (
    <Card className="overflow-hidden p-0">
      <Table className="min-w-[760px]">
        <TableHeader>
          <TableRow className="hover:bg-transparent">
            <TableHead>Video</TableHead>
            <TableHead>Length</TableHead>
            <TableHead>Stages</TableHead>
            <TableHead className="text-right">Segments</TableHead>
            <TableHead className="text-right">Took</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((v) => (
            <TableRow className="relative cursor-pointer" key={v.video_id}>
              <TableCell>
                <div className="flex gap-3">
                  <div className="relative h-[42px] w-14 shrink-0 overflow-hidden rounded-md bg-neutral-900">
                    <video
                      aria-hidden="true"
                      className="size-full object-cover"
                      muted
                      playsInline
                      preload="metadata"
                      src={`${contentPath(v.video_id)}#t=1`}
                      tabIndex={-1}
                    />
                  </div>
                  <div className="min-w-0">
                    {/* Stretched over the row, so a click anywhere opens the video. */}
                    <button
                      className="text-left font-medium outline-none after:absolute after:inset-0 after:content-[''] hover:underline focus-visible:after:ring-[3px] focus-visible:after:ring-ring/50 focus-visible:after:ring-inset"
                      onClick={() => onOpen(v)}
                      type="button"
                    >
                      {v.filename ?? v.video_id}
                    </button>
                    {v.metadata.task ? (
                      <div className="truncate text-muted-foreground text-xs">
                        {String(v.metadata.task)}
                      </div>
                    ) : null}
                    {v.index_status === "failed" ? (
                      <div className="mt-1 flex max-w-[440px] flex-wrap items-baseline gap-x-2 text-orange-800 text-xs dark:text-orange-300">
                        <span className="line-clamp-2">{errorText(v)}</span>
                        <button
                          className="relative z-10 font-medium text-foreground underline disabled:opacity-50"
                          disabled={retrying}
                          onClick={() => onRetry(v)}
                          type="button"
                        >
                          Retry
                        </button>
                      </div>
                    ) : v.index_warnings?.length ? (
                      <div className="mt-1 line-clamp-1 max-w-[440px] text-orange-800 text-xs dark:text-orange-300">
                        {v.index_warnings[0]}
                      </div>
                    ) : null}
                  </div>
                </div>
              </TableCell>
              <TableCell className="whitespace-nowrap text-muted-foreground tabular-nums">
                {v.duration_s ? fmtTime(v.duration_s) : "—"}
              </TableCell>
              <TableCell>
                <div className="flex flex-col items-start gap-1.5">
                  <VideoStatusPill video={v} />
                  <StageChips video={v} />
                </div>
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {v.segments_count ?? "—"}
              </TableCell>
              <TableCell className="whitespace-nowrap text-right text-muted-foreground tabular-nums">
                {v.index_status === "processing"
                  ? "running"
                  : v.index_status === "pending"
                    ? "queued"
                    : v.index_seconds
                      ? fmtTime(v.index_seconds)
                      : "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Card>
  );
}

function TextFilter({
  value,
  onSubmit,
}: {
  value: string;
  onSubmit: (v: string) => void;
}) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  const submit = useCallback(
    (e: FormEvent) => {
      e.preventDefault();
      onSubmit(draft.trim());
    },
    [draft, onSubmit]
  );
  const change = useCallback(
    (e: ChangeEvent<HTMLInputElement>) => setDraft(e.target.value),
    []
  );
  return (
    <form
      className="flex h-10 min-w-0 flex-[1_1_220px] items-center gap-2 rounded-xl border bg-card px-3 focus-within:ring-[3px] focus-within:ring-ring/30"
      onSubmit={submit}
    >
      <SearchIcon
        aria-hidden="true"
        className="size-4 shrink-0 text-muted-foreground"
      />
      <input
        aria-label="Filter videos by name, episode or task"
        className="min-w-0 flex-1 bg-transparent text-sm outline-none placeholder:text-muted-foreground"
        onBlur={() => draft.trim() !== value && onSubmit(draft.trim())}
        onChange={change}
        placeholder="Filter by name, episode or task"
        value={draft}
      />
    </form>
  );
}

function recipeRows(c: Collection): [string, string][] {
  const r = c.index;
  return [
    ["Segment", segmenterLabel(r)],
    [
      "Caption",
      r.segmenter === "vlm" || r.segmenter === "tempora_modal"
        ? "From the segmenter"
        : "Caption model",
    ],
    ["Transcribe", r.transcribe ? "Speech with word timings" : "Off"],
    ["Embed", `${r.embedding_model}\n${embeddingLabel(r)}`],
  ];
}

function RecipeCard({
  collection: c,
  onEdit,
}: {
  collection: Collection;
  onEdit: () => void;
}) {
  return (
    <Card className="gap-1 px-5 py-4">
      <div className="flex items-center justify-between gap-2">
        <h2 className="font-semibold text-[15px]">Index recipe</h2>
        <Button
          className="h-9 px-2 text-[13px]"
          onClick={onEdit}
          variant="link"
        >
          Details
        </Button>
      </div>
      {recipeRows(c).map(([k, v]) => (
        <div
          className="flex justify-between gap-3 border-t py-2 text-[13px]"
          key={k}
        >
          <span className="text-muted-foreground">{k}</span>
          <span className="whitespace-pre-line break-all text-right">{v}</span>
        </div>
      ))}
    </Card>
  );
}

// Median seconds per stage over the indexed videos, as bars against the total.
const TIMING_ROWS: [string, string[]][] = [
  ["Waiting for the segmenter", ["segment_queue"]],
  ["Segmenting", ["segment_remote", "segment_cut"]],
  ["Captioning", ["caption"]],
  ["Summaries", ["rollup"]],
  ["Sampling frames", ["embed_frames"]],
  ["Embedding", ["embed_api"]],
  ["Saving", ["persist", "embed_store"]],
];

function TimingsCard({
  timings,
}: {
  timings: NonNullable<Collection["stage_timings"]>;
}) {
  const m = timings.median_s;
  // Without a queue/remote split the whole segment time counts as segmenting.
  const rows = TIMING_ROWS.map(([label, keys]) => {
    let value = keys.reduce((n, k) => n + (m[k] ?? 0), 0);
    if (label === "Segmenting" && value === 0) {
      value = m.segment ?? 0;
    }
    return { label, value };
  }).filter((r) => r.value >= 0.05);
  const max = Math.max(...rows.map((r) => r.value), 0.01);
  return (
    <Card className="gap-3 px-5 py-4">
      <div>
        <h2 className="font-semibold text-[15px]">Where the time goes</h2>
        <p className="text-muted-foreground text-xs">
          Median per video over {plural(timings.videos, "indexed video")}
          {m.total ? `; ${formatDuration(m.total)} in all` : ""}.
        </p>
      </div>
      {rows.map((r) => (
        <div className="flex flex-col gap-1 text-[13px]" key={r.label}>
          <div className="flex justify-between gap-2">
            <span>{r.label}</span>
            <span className="text-muted-foreground tabular-nums">
              {formatDuration(r.value)}
            </span>
          </div>
          <div aria-hidden="true" className="h-1.5 rounded-full bg-muted">
            <div
              className="h-1.5 rounded-full bg-foreground/70"
              style={{ width: `${(100 * r.value) / max}%` }}
            />
          </div>
        </div>
      ))}
    </Card>
  );
}

function RecipeDetails({ collection: c }: { collection: Collection }) {
  const r = c.index;
  const rows: [string, string][] = [
    ["Segmenter", segmenterLabel(r)],
    ...(r.segmenter === "fixed" || r.segmenter === "shots"
      ? [
          ["Segment length", `${r.segment_seconds ?? "—"} s`] as [
            string,
            string,
          ],
        ]
      : []),
    [
      "Longest segment",
      r.segment_max_seconds ? `${r.segment_max_seconds} s` : "No limit",
    ],
    ["Segmenter instruction", r.segment_instruction || "The built-in default"],
    ["Model thinking", r.segment_thinking ? "On" : "Off"],
    ["Transcription", r.transcribe ? "On" : "Off"],
    [
      "Embedding model",
      `${r.embedding_model} (${r.embedding_provider ?? "default provider"})`,
    ],
    ["Embedding dimensions", String(r.embedding_dimensions ?? "Model default")],
    ["Embedding input", embeddingLabel(r)],
    [
      "Reranker",
      r.rerank_provider
        ? `${r.rerank_provider} ${r.rerank_model ?? ""}`
        : "Off",
    ],
  ];
  return (
    <Card className="max-w-3xl gap-0 px-5 py-2">
      {rows.map(([k, v]) => (
        <div
          className="flex flex-wrap gap-x-6 gap-y-1 border-t py-3 text-sm first:border-t-0"
          key={k}
        >
          <span className="w-48 shrink-0 text-muted-foreground">{k}</span>
          <span className="min-w-0 flex-1 break-words">{v}</span>
        </div>
      ))}
      <p className="border-t py-3 text-muted-foreground text-xs">
        Editing a collection's recipe isn't in the Studio yet. Changing the
        segmenter or embedding model re-indexes every video in the collection.
      </p>
    </Card>
  );
}

function ImportsList({ imports }: { imports: ImportRecord[] }) {
  if (imports.length === 0) {
    return (
      <Card className="items-center px-6 py-12 text-center text-muted-foreground text-sm">
        No bulk imports into this collection. Uploaded and YouTube videos don’t
        create one.
      </Card>
    );
  }
  return (
    <Card className="overflow-hidden p-0">
      <Table className="min-w-[640px]">
        <TableHeader>
          <TableRow className="hover:bg-transparent">
            <TableHead>Source</TableHead>
            <TableHead>Started</TableHead>
            <TableHead>Progress</TableHead>
            <TableHead>Result</TableHead>
            <TableHead>Estimated cost</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {imports.map((imp) => {
            const failed = imp.counts.failed + imp.counts.failed_to_queue;
            return (
              <TableRow key={imp.id}>
                <TableCell className="max-w-[320px]">
                  <div className="truncate" title={imp.uri}>
                    {importSource(imp.uri)} ·{" "}
                    {plural(imp.counts.listed, "video")}
                  </div>
                </TableCell>
                <TableCell className="text-muted-foreground">
                  {new Date(imp.created_at).toLocaleString()}
                </TableCell>
                <TableCell className="tabular-nums">
                  {imp.counts.indexed + imp.counts.failed} of{" "}
                  {imp.counts.queued + imp.counts.skipped_duplicate}
                </TableCell>
                <TableCell>
                  {imp.status === "running" ? (
                    <StatusPill tone="info">Indexing</StatusPill>
                  ) : imp.status === "cancelled" ? (
                    <StatusPill tone="neutral">Cancelled</StatusPill>
                  ) : failed > 0 || imp.status === "failed" ? (
                    <StatusPill tone="warning">{failed} failed</StatusPill>
                  ) : (
                    <StatusPill tone="success">Done</StatusPill>
                  )}
                </TableCell>
                <TableCell className="text-muted-foreground tabular-nums">
                  ${imp.estimate.cost_usd.toFixed(2)}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </Card>
  );
}
