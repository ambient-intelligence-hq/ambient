"use client";

import { ArrowRightIcon, RotateCcwIcon, XIcon } from "lucide-react";
import dynamic from "next/dynamic";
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
  CornerBox,
  Eyebrow,
  SpecList,
  StatusPill,
  VideoThumb,
} from "@/components/ds";
import {
  embeddingLabel,
  formatDuration,
  importSource,
  plural,
  segmenterLabel,
} from "@/components/library/labels";
import { PageHeader, PromptField } from "@/components/library/page-header";
import { fmtTime } from "@/components/search/clip";
import { Button } from "@/components/ui/button";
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
import {
  TAB_TRIGGER,
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@/components/ui/tabs";
import { useIsAdmin } from "@/hooks/use-role";
import { indexApi, indexFetcher, indexPath } from "@/lib/ambient/index-client";
import type {
  Collection,
  CollectionVideo,
  CollectionVideosPage,
  ImportRecord,
} from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";
import { CollectionAbout } from "./details";
import { errorText, StageChips, VideoStatusPill } from "./stages";
import { VideoSheet } from "./video-sheet";

const PAGE = 50;
const STATUSES = [
  { label: "All statuses", value: "all" },
  { label: "Failed", value: "failed" },
  { label: "Indexing", value: "indexing" },
  { label: "Indexed", value: "ready" },
] as const;
type Tab = "videos" | "tables" | "about" | "recipe" | "imports";

// The Tables tab brings a SQL editor, a data grid and DuckDB: loaded only when
// it is opened.
const TablesTab = dynamic(
  () => import("@/components/tables/tables-tab").then((m) => m.TablesTab),
  { loading: () => <div aria-busy="true" className="min-h-60" />, ssr: false }
);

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

  // Members see the videos and can search and ask; managing the collection
  // (adding videos, retries, the recipe, imports) is for admins.
  const isAdmin = useIsAdmin();
  const imports = useSWR<{ data: ImportRecord[] }>(
    isAdmin ? indexPath("imports") : null,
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
  const remove = useCallback(
    async (v: CollectionVideo) => {
      const res = await fetch(
        `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/ambient/files/${encodeURIComponent(v.video_id)}`,
        { method: "DELETE" }
      );
      if (!res.ok) {
        const body = await res.json().catch(() => null);
        toast.error(
          body?.error ?? `Could not remove the video (${res.status})`
        );
        return;
      }
      toast.success(`Removed ${v.filename ?? v.video_id}`);
      setOpenId(null);
      await refresh();
    },
    [refresh]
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
        <CornerBox className="flex flex-col items-center gap-2 px-6 py-14 text-center">
          <p className="font-medium">Couldn’t load this collection</p>
          <p className="max-w-md text-muted-foreground text-sm">
            {(collection.error as Error).message}
          </p>
        </CornerBox>
      </Shell>
    );
  }

  return (
    <Shell>
      <PageHeader
        actions={
          <>
            {isAdmin ? (
              <Button asChild variant="outline">
                <Link
                  href={`/library/new?collection=${encodeURIComponent(id)}`}
                >
                  Add videos
                </Link>
              </Button>
            ) : null}
            <Button asChild>
              <Link href={`/?collection=${encodeURIComponent(id)}`}>
                Ask the agent
                <ArrowRightIcon />
              </Link>
            </Button>
          </>
        }
        breadcrumb={
          <>
            <Link href="/library">Library</Link> / {c?.name ?? "…"}
          </>
        }
        description={
          c && (c.description || isAdmin) ? (
            <span className="flex flex-col items-start gap-2.5">
              {c.description ? (
                <span className="line-clamp-2">{c.description}</span>
              ) : null}
              {isAdmin ? (
                <StatusPill
                  tone={c.visibility === "public" ? "good" : "neutral"}
                >
                  {c.visibility === "public"
                    ? "Public"
                    : "Private · admins only"}
                </StatusPill>
              ) : null}
            </span>
          ) : undefined
        }
        live={indexing}
        title={c?.name ?? "Collection"}
      />

      <Tabs onValueChange={(v) => setQuery({ tab: v })} value={tab}>
        <TabsList>
          <TabsTrigger value="videos">Videos</TabsTrigger>
          <Link
            className={TAB_TRIGGER}
            href={`/search?collection=${encodeURIComponent(id)}`}
          >
            Search
          </Link>
          <TabsTrigger value="tables">Tables</TabsTrigger>
          <TabsTrigger value="about">About</TabsTrigger>
          <TabsTrigger value="recipe">Recipe</TabsTrigger>
          {isAdmin ? <TabsTrigger value="imports">Imports</TabsTrigger> : null}
        </TabsList>

        <TabsContent className="flex flex-col gap-5" value="videos">
          {c ? (
            <ProgressCard
              cancelImport={running ? cancelImport : undefined}
              collection={c}
              onRetryFailed={isAdmin ? retryFailed : undefined}
              retrying={retrying}
            />
          ) : (
            <Skeleton className="h-28 rounded-none" />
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
                    className="h-9! rounded-md border-line-strong bg-panel"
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
                      className="h-9! rounded-md border-line-strong bg-panel"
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
                onRetry={isAdmin ? (v) => retry([v.video_id]) : undefined}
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

        <TabsContent value="tables">
          {tab === "tables" ? (
            <TablesTab
              collectionId={c?.id ?? id}
              collectionName={c?.name}
              isAdmin={isAdmin}
            />
          ) : null}
        </TabsContent>

        <TabsContent value="about">
          {c ? (
            <CollectionAbout
              canEdit={isAdmin}
              collection={c}
              key={c.updated_at}
              onSaved={(next) => collection.mutate(next, { revalidate: false })}
            />
          ) : (
            <Skeleton className="h-64 rounded-none" />
          )}
        </TabsContent>

        <TabsContent value="recipe">
          {c ? (
            <RecipeDetails collection={c} />
          ) : (
            <Skeleton className="h-64 rounded-none" />
          )}
        </TabsContent>

        <TabsContent value="imports">
          <ImportsList imports={mine} />
        </TabsContent>
      </Tabs>

      <VideoSheet
        onClose={() => setOpenId(null)}
        onRemove={isAdmin ? remove : undefined}
        onRetry={isAdmin ? (v) => retry([v.video_id]) : undefined}
        retrying={retrying}
        video={open}
      />
    </Shell>
  );
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-6 px-4 pt-8 pb-12 md:px-10">
      {children}
    </div>
  );
}

function ProgressCard({
  collection: c,
  onRetryFailed,
  retrying,
  cancelImport,
}: {
  collection: Collection;
  onRetryFailed?: () => void;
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
    <CornerBox className="flex flex-col gap-3.5 px-5 py-5" ticks="top">
      <div className="flex flex-wrap items-baseline gap-x-5 gap-y-1.5">
        <Eyebrow live={pending > 0}>
          {pending > 0
            ? "Indexing"
            : failed > 0
              ? "Needs attention"
              : "Indexed"}
        </Eyebrow>
        <h2 className="font-medium text-lg tracking-[-0.02em]">{title}</h2>
        <p className="text-[13px] text-muted-foreground">{note}</p>
        {cancelImport ? (
          <Button
            className="ml-auto"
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
          className="flex h-1 overflow-hidden bg-panel-top"
          role="img"
        >
          <div className="bg-good" style={{ width: pct(indexed) }} />
          <div className="bg-brand" style={{ width: pct(pending) }} />
          <div className="bg-bad" style={{ width: pct(failed) }} />
        </div>
      ) : null}
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1 font-ds-mono text-xs uppercase tracking-[0.06em]">
        <Count n={indexed} tone="text-good" word="indexed" />
        {pending > 0 ? (
          <Count n={pending} tone="text-brand-text" word="indexing or queued" />
        ) : null}
        {failed > 0 ? (
          <>
            <Count n={failed} tone="text-bad" word="failed" />
            {onRetryFailed ? (
              <button
                className="inline-flex items-center gap-1.5 text-text-secondary uppercase underline underline-offset-[3px] hover:text-foreground disabled:opacity-50"
                disabled={retrying}
                onClick={onRetryFailed}
                type="button"
              >
                <RotateCcwIcon className="size-3" />
                Retry failed
              </button>
            ) : null}
          </>
        ) : null}
      </div>
    </CornerBox>
  );
}

function Count({ n, word, tone }: { n: number; word: string; tone: string }) {
  return (
    <span className={tone}>
      {n.toLocaleString()} {word}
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
  onRetry?: (v: CollectionVideo) => void;
}) {
  if (loading && rows.length === 0) {
    return <Skeleton className="h-96 rounded-none" />;
  }
  if (rows.length === 0) {
    return (
      <div className="border border-line bg-panel px-6 py-12 text-center text-muted-foreground text-sm">
        No videos match these filters.
      </div>
    );
  }
  return (
    <div className="border border-line bg-panel">
      <Table className="min-w-[760px]">
        <TableHeader>
          <TableRow className="border-line hover:bg-transparent">
            <TableHead className={TH}>Video</TableHead>
            <TableHead className={TH}>Length</TableHead>
            <TableHead className={TH}>Stages</TableHead>
            <TableHead className={cn(TH, "text-right")}>Segments</TableHead>
            <TableHead className={cn(TH, "text-right")}>Took</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((v) => (
            <TableRow
              className="relative cursor-pointer border-line hover:bg-wash"
              key={v.video_id}
            >
              <TableCell>
                <div className="flex gap-3">
                  <div className="relative h-[42px] w-14 shrink-0 overflow-hidden rounded-sm bg-media">
                    <VideoThumb videoId={v.video_id} />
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
                      <div className="mt-1 flex max-w-[440px] flex-wrap items-baseline gap-x-2 font-ds-mono text-[11.5px] text-bad">
                        <span className="line-clamp-2">{errorText(v)}</span>
                        {onRetry ? (
                          <button
                            className="relative z-10 text-text-secondary underline underline-offset-2 hover:text-foreground disabled:opacity-50"
                            disabled={retrying}
                            onClick={() => onRetry(v)}
                            type="button"
                          >
                            Retry
                          </button>
                        ) : null}
                      </div>
                    ) : v.index_warnings?.length ? (
                      <div className="mt-1 line-clamp-1 max-w-[440px] font-ds-mono text-[11.5px] text-muted-foreground">
                        {v.index_warnings[0]}
                      </div>
                    ) : null}
                  </div>
                </div>
              </TableCell>
              <TableCell className="whitespace-nowrap font-ds-mono text-text-secondary text-xs">
                {v.duration_s ? fmtTime(v.duration_s) : "—"}
              </TableCell>
              <TableCell>
                <div className="flex flex-col items-start gap-1.5">
                  <VideoStatusPill video={v} />
                  <StageChips video={v} />
                </div>
              </TableCell>
              <TableCell className="text-right font-ds-mono text-xs">
                {v.segments_count ?? "—"}
              </TableCell>
              <TableCell className="whitespace-nowrap text-right font-ds-mono text-muted-foreground text-xs">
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
    </div>
  );
}

// Mono uppercase table headers, as on the site.
const TH = "font-ds-mono font-normal text-[11px] uppercase tracking-[0.08em]";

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
    <form className="min-w-0 flex-[1_1_220px]" onSubmit={submit}>
      <PromptField>
        <input
          aria-label="Filter videos by name, episode or task"
          className="min-w-0 flex-1 bg-transparent text-[13px] outline-none placeholder:text-text-faint"
          onBlur={() => draft.trim() !== value && onSubmit(draft.trim())}
          onChange={change}
          placeholder="Filter by name, episode or task"
          value={draft}
        />
      </PromptField>
    </form>
  );
}

function taskLabel(mode: string): string {
  if (mode === "off") {
    return "None";
  }
  return mode === "metadata"
    ? "The video's own, if it has one"
    : "The video's own, else written from its frames";
}

function recipeRows(c: Collection): [string, string][] {
  const r = c.index;
  return [
    ["Segment", segmenterLabel(r)],
    [
      "Caption",
      r.segmenter === "vlm" ||
      r.segmenter === "tempora_modal" ||
      r.segmenter === "tempora_glm"
        ? "From the segmenter"
        : "Caption model",
    ],
    ["Transcribe", r.transcribe ? "Speech with word timings" : "Off"],
    ["Embed", r.embedding_model ?? "—"],
    ["Input", embeddingLabel(r).replace(/ embedding$/, "")],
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
    <section className="border border-line bg-panel px-5 py-4">
      <div className="flex items-center justify-between gap-2">
        <Eyebrow>Index recipe</Eyebrow>
        <button
          className="inline-flex items-center gap-1 text-[13px] text-text-secondary hover:text-foreground"
          onClick={onEdit}
          type="button"
        >
          Details <ArrowRightIcon className="size-3.5" />
        </button>
      </div>
      <SpecList
        className="mt-3"
        items={recipeRows(c).map(([k, v]) => ({
          k,
          v: <span className="break-all">{v}</span>,
        }))}
      />
    </section>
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
    <section className="flex flex-col gap-3 border border-line bg-panel px-5 py-4">
      <div>
        <Eyebrow>Where the time goes</Eyebrow>
        <p className="mt-1.5 text-[12.5px] text-muted-foreground">
          Median per video over {plural(timings.videos, "indexed video")}
          {m.total ? `; ${formatDuration(m.total)} in all` : ""}.
        </p>
      </div>
      {rows.map((r) => (
        <div className="flex flex-col gap-1.5 text-[13px]" key={r.label}>
          <div className="flex justify-between gap-2">
            <span>{r.label}</span>
            <span className="font-ds-mono text-muted-foreground text-xs">
              {formatDuration(r.value)}
            </span>
          </div>
          <div aria-hidden="true" className="h-[3px] bg-panel-top">
            <div
              className="h-[3px] bg-text-secondary"
              style={{ width: `${(100 * r.value) / max}%` }}
            />
          </div>
        </div>
      ))}
    </section>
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
    ...(r.segmenter === "tempora_glm"
      ? ([
          ["Segmenter instruction", "The wording the model was trained with"],
          ["Task line", taskLabel(r.segment_task ?? "auto")],
          [
            "Task line made of",
            r.segment_task_fields?.length
              ? r.segment_task_fields.join(" + ")
              : "The video's task",
          ],
          [
            "Answers per clip",
            r.segment_votes === 3 ? "3, voted into one" : "1",
          ],
          [
            "Arm's return to rest",
            r.segment_return === false
              ? "Part of the step before it"
              : "Its own segment",
          ],
        ] as [string, string][])
      : ([
          [
            "Segmenter instruction",
            r.segment_instruction || "The built-in default",
          ],
          ["Model thinking", r.segment_thinking ? "On" : "Off"],
        ] as [string, string][])),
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
    <CornerBox className="max-w-3xl px-5 py-4">
      <SpecList
        items={rows.map(([k, v]) => ({
          k,
          v: <span className="break-words">{v}</span>,
        }))}
      />
      <p className="border-line border-t pt-3 text-muted-foreground text-xs">
        Editing a collection's recipe isn't in the Studio yet. Changing the
        segmenter or embedding model re-indexes every video in the collection.
      </p>
    </CornerBox>
  );
}

function ImportsList({ imports }: { imports: ImportRecord[] }) {
  if (imports.length === 0) {
    return (
      <div className="border border-line bg-panel px-6 py-12 text-center text-muted-foreground text-sm">
        No bulk imports into this collection. Uploaded and YouTube videos don’t
        create one.
      </div>
    );
  }
  return (
    <div className="border border-line bg-panel">
      <Table className="min-w-[640px]">
        <TableHeader>
          <TableRow className="border-line hover:bg-transparent">
            <TableHead className={TH}>Source</TableHead>
            <TableHead className={TH}>Started</TableHead>
            <TableHead className={TH}>Progress</TableHead>
            <TableHead className={TH}>Result</TableHead>
            <TableHead className={TH}>Estimated cost</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {imports.map((imp) => {
            const failed = imp.counts.failed + imp.counts.failed_to_queue;
            return (
              <TableRow className="border-line hover:bg-wash" key={imp.id}>
                <TableCell className="max-w-[320px] py-3.5">
                  <div className="truncate" title={imp.uri}>
                    {importSource(imp.uri)} ·{" "}
                    {plural(imp.counts.listed, "video")}
                  </div>
                </TableCell>
                <TableCell className="py-3.5 font-ds-mono text-muted-foreground text-xs">
                  {new Date(imp.created_at).toLocaleString()}
                </TableCell>
                <TableCell className="py-3.5 font-ds-mono text-text-secondary text-xs">
                  {imp.counts.indexed + imp.counts.failed} of{" "}
                  {imp.counts.queued +
                    imp.counts.skipped_duplicate +
                    (imp.counts.skipped_in_flight ?? 0)}
                </TableCell>
                <TableCell className="max-w-[320px] py-3.5">
                  {imp.status === "running" ? (
                    <StatusPill tone="live">
                      {imp.listing ? "Listing" : "Indexing"}
                    </StatusPill>
                  ) : imp.status === "cancelled" ? (
                    <StatusPill tone="neutral">Cancelled</StatusPill>
                  ) : imp.status === "refused" ? (
                    <StatusPill tone="bad">Over the cost limit</StatusPill>
                  ) : failed > 0 || imp.status === "failed" ? (
                    <StatusPill tone="bad">
                      {failed > 0 ? `${failed} failed` : "Failed"}
                    </StatusPill>
                  ) : (
                    <StatusPill tone="good">Done</StatusPill>
                  )}
                  {imp.status !== "running" && imp.errors[0]?.message ? (
                    <p
                      className="mt-1.5 line-clamp-2 text-muted-foreground text-xs"
                      title={imp.errors[0].message}
                    >
                      {imp.errors[0].message}
                    </p>
                  ) : null}
                </TableCell>
                <TableCell className="py-3.5 font-ds-mono text-muted-foreground text-xs">
                  ${imp.estimate.cost_usd.toFixed(2)}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </div>
  );
}
