"use client";

import {
  ArrowRightIcon,
  ChevronDownIcon,
  DownloadIcon,
  Loader2Icon,
  SearchIcon,
  SlidersHorizontalIcon,
  XIcon,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  type ChangeEvent,
  type FormEvent,
  useCallback,
  useEffect,
  useMemo,
  useState,
} from "react";
import { createPortal } from "react-dom";
import useSWR from "swr";
import { Chip, CornerBox, Eyebrow } from "@/components/ds";
import { PageHeader } from "@/components/library/page-header";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { indexApi, indexFetcher, indexPath } from "@/lib/ambient/index-client";
import type {
  Collection,
  CollectionVideosPage,
  IndexCapabilities,
  MetadataFacets,
  Moment,
} from "@/lib/ambient/index-types";
import { cn } from "@/lib/utils";
import { MomentPreview } from "./moment-preview";
import { ResultCard } from "./result-card";
import {
  isResultView,
  ResultTile,
  type ResultView,
  sharedMeta,
  VideoGroups,
  ViewSwitch,
} from "./result-views";

const ALL = "all";
const PAGE = 10;
// Metadata keys with at most this many values get a pick list; others a text box.
const MAX_LIST_VALUES = 12;
// The layout and the ranking-details switch are a person's own preference,
// kept in their browser, not part of a search someone might share.
const VIEW_KEY = "ambient.search.view";
const RANK_KEY = "ambient.search.rank";

function remember(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Storage is blocked (private window): the choice lasts for this visit.
  }
}

type Params = {
  q: string;
  collection: string;
  filter: Record<string, string>;
  fold: boolean;
  rerank: boolean;
  k: number;
  // Search only these videos (a Tables query picked them). Empty: all of them.
  videos: string[];
};

const MAX_VIDEOS = 100;

function readParams(sp: URLSearchParams): Params {
  const filter: Record<string, string> = {};
  for (const [key, value] of sp.entries()) {
    if (key.startsWith("f.") && value) {
      filter[key.slice(2)] = value;
    }
  }
  return {
    collection: sp.get("collection") ?? "",
    filter,
    fold: sp.get("fold") !== "0",
    k: Math.min(50, Math.max(PAGE, Number(sp.get("k")) || PAGE)),
    q: sp.get("q") ?? "",
    rerank: sp.get("rerank") === "1",
    videos: (sp.get("videos") ?? "")
      .split(",")
      .filter(Boolean)
      .slice(0, MAX_VIDEOS),
  };
}

function writeParams(p: Params): string {
  const sp = new URLSearchParams();
  if (p.q) {
    sp.set("q", p.q);
  }
  if (p.collection) {
    sp.set("collection", p.collection);
  }
  for (const [k, v] of Object.entries(p.filter)) {
    sp.set(`f.${k}`, v);
  }
  if (!p.fold) {
    sp.set("fold", "0");
  }
  if (p.rerank) {
    sp.set("rerank", "1");
  }
  if (p.k !== PAGE) {
    sp.set("k", String(p.k));
  }
  if (p.videos.length) {
    sp.set("videos", p.videos.join(","));
  }
  return sp.toString();
}

// Facets counted from video rows: for an old engine whose listing has no
// `facets`, and for a search limited to some videos.
function facetsOfRows(rows: CollectionVideosPage["data"]): MetadataFacets {
  const counts: Record<string, Map<string, number>> = {};
  for (const v of rows) {
    for (const [k, val] of Object.entries(v.metadata ?? {})) {
      if (k === "path" || val === null || typeof val === "object") {
        continue;
      }
      counts[k] ??= new Map();
      counts[k].set(String(val), (counts[k].get(String(val)) ?? 0) + 1);
    }
  }
  return Object.fromEntries(
    Object.entries(counts).map(([k, m]) => [
      k,
      {
        count: [...m.values()].reduce((a, b) => a + b, 0),
        distinct: m.size,
        values: [...m.entries()].map(([value, count]) => ({ count, value })),
      },
    ])
  );
}

function facetsOf(page?: CollectionVideosPage): MetadataFacets {
  if (!page) {
    return {};
  }
  return page.facets ?? facetsOfRows(page.data);
}

// Up to this many rows are read to count filter values for a search limited
// to some videos; a larger collection keeps its whole-collection filters.
const ROWS_FOR_FACETS = 500;
const natural = new Intl.Collator("en", { numeric: true, sensitivity: "base" });

type SearchResult = { moments: Moment[]; pending: number; ms: number };

// One collection: a single engine search. All collections: the same query in
// each indexed collection, merged by fused score (RRF scores depend only on
// ranks, so they compare across collections). Rerank is always explicit: the
// engine reranks by default when it has a reranker, which costs money per query.
async function runSearch(
  p: Params,
  collections: Collection[],
  foldKey: string | null
): Promise<SearchResult> {
  const t0 = performance.now();
  const base = {
    filter: Object.keys(p.filter).length ? p.filter : null,
    group_by: foldKey ?? undefined,
    k: p.k,
    query: p.q,
    rerank: p.rerank,
    video_ids: p.videos.length ? p.videos : undefined,
  };
  if (p.collection !== ALL) {
    const r = await indexApi.search({ ...base, collection_id: p.collection });
    return {
      moments: r.data,
      ms: performance.now() - t0,
      pending: r.pending_files,
    };
  }
  const targets = collections.filter((c) => c.counts.indexed > 0);
  const results = await Promise.allSettled(
    targets.map((c) =>
      indexApi.search({ ...base, collection_id: c.id, filter: null })
    )
  );
  const ok = results.flatMap((r) =>
    r.status === "fulfilled" ? [r.value] : []
  );
  if (ok.length === 0 && results.length > 0) {
    throw (results[0] as PromiseRejectedResult).reason;
  }
  return {
    moments: ok
      .flatMap((r) => r.data)
      .sort((a, b) => b.score - a.score)
      .slice(0, p.k),
    ms: performance.now() - t0,
    pending: ok.reduce((n, r) => n + r.pending_files, 0),
  };
}

// A new chat about the selected moments. Moments from one collection open a
// chat on that collection (the agent can look around them); from several, a
// chat on just their videos. The moment ids prefill the first message, which
// the person reviews before sending.
function askHref(selected: Map<string, Moment>): string {
  const moments = [...selected.values()];
  const cols = new Set(moments.map((m) => m.collection_id).filter(Boolean));
  const videos = [...new Set(moments.map((m) => m.video_id))];
  const ask = `Look at these moments: ${moments.map((m) => m.moment_id).join(", ")}. `;
  const scope =
    cols.size === 1
      ? `collection=${encodeURIComponent([...cols][0] as string)}`
      : `videos=${videos.map(encodeURIComponent).join(",")}`;
  return `/?${scope}&ask=${encodeURIComponent(ask)}`;
}

export function SearchPage() {
  const router = useRouter();
  const pathname = usePathname();
  const sp = useSearchParams();
  const params = useMemo(
    () => readParams(new URLSearchParams(sp.toString())),
    [sp]
  );
  const setParams = useCallback(
    (next: Partial<Params>) => {
      const qs = writeParams({ ...params, ...next });
      router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
    },
    [params, pathname, router]
  );

  const { data: colData } = useSWR<{ data: Collection[] }>(
    indexPath("collections"),
    indexFetcher
  );
  const collections = useMemo(
    () => (colData?.data ?? []).filter((c) => c.counts.files > 0),
    [colData]
  );
  // No collection in the URL: the first one with indexed videos.
  useEffect(() => {
    if (!params.collection && collections.length) {
      const first =
        collections.find((c) => c.counts.indexed > 0) ?? collections[0];
      setParams({ collection: first.id });
    }
  }, [params.collection, collections, setParams]);

  const single =
    params.collection && params.collection !== ALL ? params.collection : null;
  const current = collections.find((c) => c.id === single);
  const { data: videos } = useSWR<CollectionVideosPage>(
    single
      ? indexPath(`collections/${encodeURIComponent(single)}/videos`, {
          limit: 1,
        })
      : null,
    indexFetcher
  );
  // A search limited to some videos filters by what those videos hold.
  const limited = Boolean(single && params.videos.length);
  const { data: rows } = useSWR<CollectionVideosPage>(
    limited && single
      ? indexPath(`collections/${encodeURIComponent(single)}/videos`, {
          limit: ROWS_FOR_FACETS,
        })
      : null,
    indexFetcher
  );
  const facets = useMemo(() => {
    if (limited && rows) {
      const ids = new Set(params.videos);
      const mine = rows.data.filter((v) => ids.has(v.video_id));
      if (mine.length === ids.size) {
        return facetsOfRows(mine);
      }
    }
    return facetsOf(videos);
  }, [limited, rows, params.videos, videos]);
  const { data: caps } = useSWR<IndexCapabilities>(
    indexPath("index/capabilities"),
    indexFetcher,
    { shouldRetryOnError: false }
  );

  // Fold views when the collection records one event from several cameras.
  const canFold =
    params.collection === ALL ||
    ((facets.camera?.distinct ?? 0) > 1 && "episode_index" in facets);
  const foldKey = canFold && params.fold ? "episode_index" : null;

  const ready = Boolean(
    params.q &&
      params.collection &&
      (params.collection !== ALL || collections.length)
  );
  const result = useSWR<SearchResult>(
    ready ? ["search", writeParams(params), foldKey, collections.length] : null,
    () => runSearch(params, collections, foldKey),
    { keepPreviousData: true, revalidateOnFocus: false }
  );
  const moments = result.data?.moments ?? [];

  const [openId, setOpenId] = useState<string | null>(null);
  const [extra, setExtra] = useState<Moment | null>(null);
  const [selected, setSelected] = useState<Map<string, Moment>>(new Map());
  const open =
    (extra && extra.moment_id === openId ? extra : null) ??
    moments.find((m) => m.moment_id === openId) ??
    moments[0] ??
    null;

  const onOpen = useCallback((m: Moment) => {
    setOpenId(m.moment_id);
    setExtra(null);
  }, []);
  // A neighbour segment or another camera view: fetched, then shown as a moment.
  const onOpenMoment = useCallback(
    async (id: string) => {
      const known = moments.find((m) => m.moment_id === id);
      if (known) {
        onOpen(known);
        return;
      }
      const d = await indexApi.moment(id);
      const from = open;
      setExtra({
        caption: d.caption,
        collection_id: from?.collection_id ?? null,
        end: d.end,
        label: d.label,
        metadata: d.metadata,
        moment_id: d.moment_id,
        score: 0,
        start: d.start,
        transcript_snippet: null,
        type: "moment",
        video_id: d.video_id,
        why: from?.why.also?.includes(id)
          ? {
              also: [
                from.moment_id,
                ...(from.why.also ?? []).filter((x) => x !== id),
              ],
            }
          : {},
      });
      setOpenId(d.moment_id);
    },
    [moments, onOpen, open]
  );
  const onToggleSelect = useCallback((m: Moment) => {
    setSelected((prev) => {
      const next = new Map(prev);
      if (next.has(m.moment_id)) {
        next.delete(m.moment_id);
      } else {
        next.set(m.moment_id, m);
      }
      return next;
    });
  }, []);
  const clearSelection = useCallback(() => setSelected(new Map()), []);
  const exportSelection = useCallback(() => {
    const blob = new Blob([JSON.stringify([...selected.values()], null, 2)], {
      type: "application/json",
    });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "moments.json";
    a.click();
    URL.revokeObjectURL(a.href);
  }, [selected]);

  const names = useMemo(
    () => new Map(collections.map((c) => [c.id, c.name])),
    [collections]
  );

  const [view, setViewState] = useState<ResultView>("grid");
  const [showRank, setShowRankState] = useState(false);
  useEffect(() => {
    try {
      const saved = localStorage.getItem(VIEW_KEY);
      if (isResultView(saved)) {
        setViewState(saved);
      }
      setShowRankState(localStorage.getItem(RANK_KEY) === "1");
    } catch {
      // Storage is blocked: keep the defaults.
    }
  }, []);
  const setView = useCallback((v: ResultView) => {
    setViewState(v);
    remember(VIEW_KEY, v);
  }, []);
  const setShowRank = useCallback((v: boolean) => {
    setShowRankState(v);
    remember(RANK_KEY, v ? "1" : "0");
  }, []);
  const shared = useMemo(() => sharedMeta(moments), [moments]);
  const sharedKeys = useMemo(() => new Set(shared.map(([k]) => k)), [shared]);
  const allNames = params.collection === ALL ? names : undefined;
  const busy = result.isLoading || result.isValidating;
  const summary = [
    busy ? null : result.data
      ? `${moments.length} ${moments.length === 1 ? "moment" : "moments"} in ${(result.data.ms / 1000).toFixed(1)} s`
      : null,
    current && params.videos.length
      ? `${params.videos.length} of ${current.counts.files.toLocaleString()} videos searched`
      : null,
    current && !params.videos.length
      ? `${current.counts.indexed.toLocaleString()} of ${current.counts.files.toLocaleString()} videos indexed`
      : null,
    params.collection === ALL ? `${collections.length} collections` : null,
    result.data?.pending ? `${result.data.pending} still indexing` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <div className="mx-auto flex min-h-dvh w-full max-w-[1400px] flex-col px-4 pt-8 pb-5 md:px-9">
      <PageHeader
        breadcrumb={
          current
            ? `Search · ${current.name}`
            : params.collection === ALL
              ? "Search · all collections"
              : "Search"
        }
        className="pb-5"
        title="Search"
      />
      <SearchBar
        collection={params.collection}
        collections={collections}
        initialQuery={params.q}
        onSubmit={(q, collection) =>
          setParams({
            collection,
            filter: collection === params.collection ? params.filter : {},
            k: PAGE,
            q,
          })
        }
      />

      <CornerBox className="mt-4 mb-24 flex flex-col">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-2 border-line border-b bg-bg-subtle px-3 py-2">
          {params.videos.length > 0 ? (
            <button
              className="flex h-8 items-center gap-1.5 rounded-md border border-brand bg-accent-soft px-2.5 text-[12.5px] hover:bg-panel"
              onClick={() => setParams({ k: PAGE, videos: [] })}
              title="A table query picked these videos. Click to search the whole collection."
              type="button"
            >
              {params.videos.length === 1
                ? "1 video"
                : `${params.videos.length} videos`}{" "}
              from a table query
              <XIcon aria-label="Remove" className="size-3.5" />
            </button>
          ) : null}
          <Filters
            allMode={params.collection === ALL}
            facets={facets}
            filter={params.filter}
            onChange={(filter) => setParams({ filter, k: PAGE })}
          />
          <span className="ml-auto flex flex-wrap items-center gap-x-3 gap-y-2">
            <span className="font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
              {busy ? (
                <span className="inline-flex items-center gap-1.5 pr-1.5">
                  <Loader2Icon className="size-3.5 animate-spin" /> Searching…
                </span>
              ) : null}
              {summary}
            </span>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  aria-label="Search options"
                  size="icon-sm"
                  title="Search options"
                  variant="outline"
                >
                  <SlidersHorizontalIcon />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                {canFold ? (
                  <DropdownMenuCheckboxItem
                    checked={params.fold}
                    onCheckedChange={(fold) => setParams({ fold })}
                  >
                    One result per episode (fold camera views)
                  </DropdownMenuCheckboxItem>
                ) : null}
                {caps?.rerank.available ? (
                  <DropdownMenuCheckboxItem
                    checked={params.rerank}
                    onCheckedChange={(rerank) => setParams({ rerank })}
                  >
                    Rerank (slower, costs per search)
                  </DropdownMenuCheckboxItem>
                ) : null}
                <DropdownMenuCheckboxItem
                  checked={showRank}
                  onCheckedChange={setShowRank}
                >
                  Ranking details
                </DropdownMenuCheckboxItem>
              </DropdownMenuContent>
            </DropdownMenu>
            <ViewSwitch onChange={setView} view={view} />
          </span>
        </div>

        {moments.length > 0 && shared.length > 0 ? (
          <div className="flex min-w-0 flex-wrap items-center gap-1.5 border-line border-b px-3.5 py-2">
            <Eyebrow className="pr-1">All results</Eyebrow>
            {shared.map(([k, v]) => (
              <Chip className="max-w-full" dashed key={k} title={v}>
                <span className="truncate">
                  {k.replaceAll("_", " ")}: {v}
                </span>
              </Chip>
            ))}
          </div>
        ) : null}

        <div className="flex flex-col lg:flex-row">
          <section aria-label="Results" className="min-w-0 flex-1">
            {result.error ? (
              <div className="flex flex-col items-center gap-2 px-6 py-12 text-center">
                <p className="font-medium">Search failed</p>
                <p className="max-w-md font-ds-mono text-bad text-xs">
                  {(result.error as Error).message}
                </p>
              </div>
            ) : params.q ? (
              result.isLoading && !result.data ? (
                [0, 1, 2, 3].map((i) => (
                  <Skeleton className="m-3.5 h-[112px] rounded-sm" key={i} />
                ))
              ) : moments.length === 0 ? (
                <div className="flex flex-col items-center gap-2 px-6 py-14 text-center">
                  <p className="font-medium">No moments found</p>
                  <p className="max-w-md text-muted-foreground text-sm">
                    Try other words
                    {Object.keys(params.filter).length
                      ? " or clear a filter"
                      : ""}
                    .
                  </p>
                </div>
              ) : (
                <>
                  {view === "grid" ? (
                    <div className="grid grid-cols-[repeat(auto-fill,minmax(170px,1fr))] gap-x-3.5 gap-y-5 p-3.5">
                      {moments.map((m, i) => (
                        <ResultTile
                          collectionName={allNames?.get(m.collection_id ?? "")}
                          key={m.moment_id}
                          moment={m}
                          onOpen={onOpen}
                          onToggleSelect={onToggleSelect}
                          open={open?.moment_id === m.moment_id}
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
                      names={allNames}
                      onOpen={onOpen}
                      onToggleSelect={onToggleSelect}
                      openId={open?.moment_id ?? null}
                      selected={selected}
                      sharedKeys={sharedKeys}
                      showRank={showRank}
                    />
                  ) : (
                    moments.map((m, i) => (
                      <ResultCard
                        collectionName={allNames?.get(m.collection_id ?? "")}
                        key={m.moment_id}
                        moment={m}
                        onOpen={onOpen}
                        onToggleSelect={onToggleSelect}
                        open={open?.moment_id === m.moment_id}
                        rank={i + 1}
                        selected={selected.has(m.moment_id)}
                        sharedKeys={sharedKeys}
                        showRank={showRank}
                      />
                    ))
                  )}
                  {moments.length >= params.k && params.k < 50 ? (
                    <div className="flex justify-center border-line border-t p-3">
                      <Button
                        onClick={() =>
                          setParams({ k: Math.min(50, params.k + PAGE) })
                        }
                        variant="outline"
                      >
                        Show more
                      </Button>
                    </div>
                  ) : null}
                </>
              )
            ) : (
              <div className="flex flex-col items-center gap-2 px-6 py-14 text-center">
                <SearchIcon className="size-5 text-muted-foreground" />
                <p className="font-medium">Search for a moment</p>
                <p className="max-w-md text-muted-foreground text-sm">
                  Describe an action, an object or something said, for example
                  “closing a zip bag”.
                </p>
              </div>
            )}
          </section>

          {open ? (
            <div className="w-full shrink-0 border-line border-t bg-bg-subtle lg:w-[380px] lg:border-t-0 lg:border-l">
              <div className="lg:sticky lg:top-4">
                <MomentPreview
                  embedded
                  moment={open}
                  onOpenMoment={onOpenMoment}
                />
              </div>
            </div>
          ) : null}
        </div>
      </CornerBox>

      {/* Portalled: SidebarInset has a transform, which would pin a fixed bar
          to the page instead of the window. */}
      {selected.size > 0 && typeof document !== "undefined"
        ? createPortal(
            <div className="-translate-x-1/2 fixed bottom-4 left-1/2 z-20 flex max-w-[calc(100vw-2rem)] flex-wrap items-center gap-2.5 rounded-md border border-line-strong bg-panel-top py-2 pr-2 pl-4 text-foreground shadow-[var(--shadow-float)]">
              <Eyebrow className="text-foreground">
                {selected.size} selected
              </Eyebrow>
              <Button asChild>
                <Link href={askHref(selected)}>
                  Ask the agent about these
                  <ArrowRightIcon />
                </Link>
              </Button>
              <Button onClick={exportSelection} variant="outline">
                <DownloadIcon />
                Export JSON
              </Button>
              <Button onClick={clearSelection} variant="ghost">
                <XIcon />
                Clear
              </Button>
            </div>,
            document.body
          )
        : null}
    </div>
  );
}

function SearchBar({
  collections,
  collection,
  initialQuery,
  onSubmit,
}: {
  collections: Collection[];
  collection: string;
  initialQuery: string;
  onSubmit: (q: string, collection: string) => void;
}) {
  const [q, setQ] = useState(initialQuery);
  useEffect(() => setQ(initialQuery), [initialQuery]);
  const submit = useCallback(
    (e: FormEvent) => {
      e.preventDefault();
      onSubmit(q.trim(), collection);
    },
    [collection, onSubmit, q]
  );
  const onChange = useCallback(
    (e: ChangeEvent<HTMLInputElement>) => setQ(e.target.value),
    []
  );
  const onCollection = useCallback(
    (value: string) => onSubmit(q.trim(), value),
    [onSubmit, q]
  );
  return (
    <form
      className="flex flex-wrap items-stretch border border-line bg-panel focus-within:ring-[3px] focus-within:ring-ring/30"
      onSubmit={submit}
    >
      <Eyebrow className="border-line border-r px-4">Ask</Eyebrow>
      <Select onValueChange={onCollection} value={collection || undefined}>
        <SelectTrigger
          aria-label="Collection"
          className="h-auto! min-h-[52px] min-w-48 rounded-none border-0 border-line border-r bg-transparent font-medium shadow-none dark:bg-transparent"
        >
          <SelectValue placeholder="Collection" />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL}>All collections</SelectItem>
          {collections.map((c) => (
            <SelectItem key={c.id} value={c.id}>
              {c.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <label className="flex min-h-[52px] min-w-0 flex-[1_1_320px] items-center gap-2.5 px-3.5">
        <span aria-hidden="true" className="font-ds-mono text-brand">
          &gt;
        </span>
        <input
          aria-label="Search moments"
          className="min-w-0 flex-1 bg-transparent text-[15px] outline-none placeholder:text-text-faint"
          onChange={onChange}
          placeholder="Describe a moment, e.g. closing a zip bag"
          value={q}
        />
      </label>
      <span className="flex items-center p-2">
        <Button type="submit">
          Search
          <ArrowRightIcon />
        </Button>
      </span>
    </form>
  );
}

const chipClass = (on: boolean) =>
  cn(
    "flex h-8 max-w-[260px] items-center gap-1.5 rounded-md border px-2.5 text-[12.5px] transition-colors",
    on
      ? "border-brand bg-accent-soft text-foreground"
      : "border-line bg-panel text-text-secondary hover:text-foreground"
  );

// The collection's metadata as a row of filter chips: a short list of values
// opens as a menu, anything longer as a text box.
function Filters({
  facets,
  filter,
  allMode,
  onChange,
}: {
  facets: MetadataFacets;
  filter: Record<string, string>;
  allMode: boolean;
  onChange: (f: Record<string, string>) => void;
}) {
  if (allMode) {
    return (
      <span className="text-muted-foreground text-xs">
        Pick one collection to filter by its metadata.
      </span>
    );
  }
  // A field with one value has nothing to choose, unless it is already set.
  const keys = Object.entries(facets).filter(
    ([k, f]) => f.distinct > 1 || k in filter
  );
  const set = (key: string, value: string | null) => {
    const next = { ...filter };
    if (value) {
      next[key] = value;
    } else {
      delete next[key];
    }
    onChange(next);
  };
  return (
    <>
      {keys.map(([key, f]) => {
        const label = key.replaceAll("_", " ");
        const chosen = filter[key];
        const trigger = (
          <button className={chipClass(Boolean(chosen))} type="button">
            <span className="shrink-0 capitalize">{label}</span>
            {chosen ? (
              <span className="truncate font-medium">{chosen}</span>
            ) : null}
            <ChevronDownIcon className="size-3.5 shrink-0 text-muted-foreground" />
          </button>
        );
        if (f.distinct > MAX_LIST_VALUES) {
          return (
            <Popover key={key}>
              <PopoverTrigger asChild>{trigger}</PopoverTrigger>
              <PopoverContent align="start" className="w-64 p-3">
                <TextFilter
                  label={label}
                  onChange={(v) => set(key, v)}
                  value={chosen ?? ""}
                />
              </PopoverContent>
            </Popover>
          );
        }
        const values = [...f.values].sort((a, b) =>
          natural.compare(a.value, b.value)
        );
        return (
          <DropdownMenu key={key}>
            <DropdownMenuTrigger asChild>{trigger}</DropdownMenuTrigger>
            <DropdownMenuContent
              align="start"
              className="max-h-80 max-w-[min(90vw,420px)]"
            >
              {values.map(({ value, count }) => (
                <DropdownMenuCheckboxItem
                  checked={chosen === value}
                  key={value}
                  onCheckedChange={(v) => set(key, v ? value : null)}
                >
                  <span className="min-w-0 flex-1 truncate" title={value}>
                    {value}
                  </span>
                  <span className="pl-4 font-ds-mono text-[11px] text-muted-foreground">
                    {count}
                  </span>
                </DropdownMenuCheckboxItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        );
      })}
      {Object.keys(filter).length > 0 ? (
        <button
          className="px-1 text-[12.5px] text-muted-foreground hover:text-foreground hover:underline"
          onClick={() => onChange({})}
          type="button"
        >
          Clear filters
        </button>
      ) : null}
    </>
  );
}

function TextFilter({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string;
  onChange: (v: string | null) => void;
}) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  return (
    <form
      className="flex flex-col gap-1.5"
      onSubmit={(e) => {
        e.preventDefault();
        onChange(draft.trim() || null);
      }}
    >
      <label
        className="font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]"
        htmlFor={`f-${label}`}
      >
        {label}
      </label>
      <input
        className="h-9 w-full rounded-md border border-line-strong bg-panel px-2.5 outline-none placeholder:text-text-faint focus-visible:ring-[3px] focus-visible:ring-ring/30"
        id={`f-${label}`}
        onBlur={() => onChange(draft.trim() || null)}
        onChange={(e) => setDraft(e.target.value)}
        placeholder="Any"
        value={draft}
      />
    </form>
  );
}
