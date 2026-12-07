"use client";

import {
  AlertCircleIcon,
  CheckIcon,
  LibraryIcon,
  Loader2Icon,
  PlusIcon,
  SearchIcon,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type ChangeEvent, type FormEvent, useCallback, useState } from "react";
import useSWR from "swr";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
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
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { indexFetcher, indexPath } from "@/lib/ambient/index-client";
import type {
  Collection,
  CollectionVideo,
  CollectionVideosPage,
  ImportRecord,
} from "@/lib/ambient/index-types";
import {
  collectionState,
  formatDuration,
  importSource,
  plural,
  recipeChips,
  sourceLabel,
} from "./labels";
import { PageHeader } from "./page-header";
import { StatusPill } from "./status-pill";

const contentPath = (id: string) =>
  `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/ambient/files/${encodeURIComponent(id)}/content`;

// Library: every collection with its indexing state, recipe and a peek at its
// videos, plus the recent bulk imports. Polls while anything is still indexing.
export function LibraryPage() {
  const collections = useSWR<{ data: Collection[] }>(
    indexPath("collections"),
    indexFetcher,
    {
      refreshInterval: (latest) =>
        latest?.data.some((c) => c.counts.pending > 0) ? 5000 : 0,
    }
  );
  const imports = useSWR<{ data: ImportRecord[] }>(
    indexPath("imports"),
    indexFetcher,
    {
      refreshInterval: (latest) =>
        latest?.data.some((i) => i.status === "running") ? 5000 : 0,
    }
  );
  const list = (collections.data?.data ?? []).filter(
    // The seeded default collection is noise until something lands in it.
    (c) => c.counts.files > 0 || c.id !== "default"
  );
  // Dry-run records ("estimated") are previews, not imports that ran.
  const ran = (imports.data?.data ?? []).filter(
    (i) => i.status !== "estimated"
  );

  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-7 px-4 pt-7 pb-8 md:px-9">
      <PageHeader
        actions={<HeaderActions />}
        description="Collections of indexed video. Each collection keeps one index recipe, so every video in it is searchable the same way."
        title="Library"
      />

      {collections.error ? (
        <ErrorState message={(collections.error as Error).message} />
      ) : collections.isLoading ? (
        <div className="grid grid-cols-[repeat(auto-fill,minmax(300px,1fr))] gap-4">
          {[0, 1, 2].map((i) => (
            <Skeleton className="h-80" key={i} />
          ))}
        </div>
      ) : list.length === 0 ? (
        <EmptyState />
      ) : (
        <section
          aria-label="Collections"
          className="grid grid-cols-[repeat(auto-fill,minmax(300px,1fr))] gap-4"
        >
          {list.map((c) => (
            <CollectionCard
              collection={c}
              imports={ran.filter((i) => i.collection_id === c.id)}
              key={c.id}
            />
          ))}
        </section>
      )}

      {ran.length > 0 ? (
        <RecentImports collections={list} imports={ran.slice(0, 8)} />
      ) : null}
    </div>
  );
}

function HeaderActions() {
  const router = useRouter();
  const [q, setQ] = useState("");
  const onSubmit = useCallback(
    (e: FormEvent) => {
      e.preventDefault();
      const query = q.trim();
      router.push(
        query
          ? `/search?collection=all&q=${encodeURIComponent(query)}`
          : "/search?collection=all"
      );
    },
    [q, router]
  );
  const onChange = useCallback(
    (e: ChangeEvent<HTMLInputElement>) => setQ(e.target.value),
    []
  );
  return (
    <>
      <form
        className="flex h-10 w-full min-w-0 items-center gap-2 rounded-xl border bg-card px-3 text-muted-foreground shadow-[var(--shadow-card)] focus-within:ring-[3px] focus-within:ring-ring/30 sm:w-72"
        onSubmit={onSubmit}
      >
        <SearchIcon aria-hidden="true" className="size-4 shrink-0" />
        <input
          aria-label="Search all collections"
          className="min-w-0 flex-1 bg-transparent text-foreground text-sm outline-none placeholder:text-muted-foreground"
          onChange={onChange}
          placeholder="Search all collections"
          value={q}
        />
      </form>
      <Button asChild className="h-10 rounded-xl px-4">
        <Link href="/library/new">
          <PlusIcon />
          New collection
        </Link>
      </Button>
    </>
  );
}

function CollectionCard({
  collection: c,
  imports,
}: {
  collection: Collection;
  imports: ImportRecord[];
}) {
  // One listing per card gives the thumbnails, the segment total and the camera count.
  const { data } = useSWR<CollectionVideosPage>(
    c.counts.files > 0
      ? indexPath(`collections/${encodeURIComponent(c.id)}/videos`, {
          sort: "name",
        })
      : null,
    indexFetcher
  );
  const videos = [...(data?.data ?? [])].sort((a, b) =>
    (a.filename ?? a.video_id).localeCompare(b.filename ?? b.video_id)
  );
  const ready = videos.filter((v) => v.index_status === "ready");
  const segments = ready.reduce((n, v) => n + (v.segments_count ?? 0), 0);
  const cameras = new Set(
    videos
      .map((v) => v.metadata.camera)
      .filter((x) => x !== undefined && x !== null)
  ).size;
  const state = collectionState(c);
  const source = sourceLabel(
    imports.map((i) => i.uri),
    c.counts.files
  );
  const chips = [
    ...recipeChips(c.index),
    ...(cameras > 1 ? [`${cameras} cameras`] : []),
  ];

  return (
    <Card className="min-w-0 gap-3 p-4">
      <Thumbnails videos={(ready.length ? ready : videos).slice(0, 4)} />

      <div className="flex items-start gap-2 pt-1">
        <h2 className="min-w-0 flex-1 truncate font-semibold text-base">
          <Link
            className="hover:underline"
            href={`/library/${encodeURIComponent(c.id)}`}
          >
            {c.name}
          </Link>
        </h2>
        <CollectionPill collection={c} />
      </div>

      <p className="text-muted-foreground text-sm">
        {plural(c.counts.files, "video")}
        {data ? ` · ${plural(segments, "segment")}` : ""}
        {source ? ` · ${source}` : ""}
      </p>

      {state.kind === "indexing" ? (
        <Progress
          aria-label={`${state.done} of ${state.total} videos processed`}
          className="[&>[data-slot=progress-indicator]]:bg-blue-600 dark:[&>[data-slot=progress-indicator]]:bg-blue-400"
          value={(100 * state.done) / Math.max(1, state.total)}
        />
      ) : null}

      <div className="flex flex-wrap gap-1.5">
        {chips.map((chip) => (
          <span
            className="rounded-md bg-muted px-2 py-1 text-muted-foreground text-xs"
            key={chip}
          >
            {chip}
          </span>
        ))}
      </div>

      <div className="mt-auto flex gap-2 border-t pt-3">
        {state.kind === "failed" ? (
          <Button asChild className="h-10 flex-1 rounded-xl" variant="outline">
            <Link href={`/library/${encodeURIComponent(c.id)}?status=failed`}>
              Review failures
            </Link>
          </Button>
        ) : null}
        <Button asChild className="h-10 flex-1 rounded-xl" variant="outline">
          <Link href={`/search?collection=${encodeURIComponent(c.id)}`}>
            Search
          </Link>
        </Button>
        {state.kind === "failed" ? null : (
          <Tooltip>
            <TooltipTrigger asChild>
              {/* A span keeps the tooltip working on a disabled button. */}
              <span className="flex flex-1">
                <Button
                  className="h-10 flex-1 rounded-xl"
                  disabled
                  variant="outline"
                >
                  Ask the agent
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent>Collection chats are the next step</TooltipContent>
          </Tooltip>
        )}
      </div>
    </Card>
  );
}

// Four frames from the collection's first videos, labelled by camera when the
// videos carry one. Each is the video itself, paused one second in.
function Thumbnails({ videos }: { videos: CollectionVideo[] }) {
  return (
    <div aria-hidden="true" className="grid grid-cols-4 gap-1.5">
      {[0, 1, 2, 3].map((i) => {
        const v = videos[i];
        const camera = v?.metadata.camera;
        return (
          <div
            className="relative aspect-[4/3] overflow-hidden rounded-lg bg-neutral-900"
            key={v?.video_id ?? i}
          >
            {v ? (
              <video
                className="size-full object-cover"
                muted
                playsInline
                preload="metadata"
                src={`${contentPath(v.video_id)}#t=1`}
                tabIndex={-1}
              />
            ) : null}
            {camera === undefined || camera === null ? null : (
              <span className="absolute bottom-1 left-1 max-w-[calc(100%-8px)] truncate rounded bg-black/60 px-1 font-mono text-[10px] text-white/90">
                {String(camera)}
              </span>
            )}
          </div>
        );
      })}
    </div>
  );
}

function CollectionPill({ collection }: { collection: Collection }) {
  const state = collectionState(collection);
  switch (state.kind) {
    case "empty":
      return <StatusPill tone="neutral">Empty</StatusPill>;
    case "indexing":
      return (
        <StatusPill tone="info">
          <Loader2Icon className="animate-spin" />
          Indexing {state.done} of {state.total}
        </StatusPill>
      );
    case "failed":
      return (
        <StatusPill tone="warning">
          <AlertCircleIcon />
          {state.failed} failed
        </StatusPill>
      );
    default:
      return (
        <StatusPill tone="success">
          <CheckIcon />
          Indexed
        </StatusPill>
      );
  }
}

function RecentImports({
  imports,
  collections,
}: {
  imports: ImportRecord[];
  collections: Collection[];
}) {
  const names = new Map(collections.map((c) => [c.id, c.name]));
  return (
    <section aria-labelledby="recent-imports" className="flex flex-col gap-3">
      <h2 className="font-semibold text-base" id="recent-imports">
        Recent imports
      </h2>
      <Card className="overflow-hidden p-0">
        <Table className="min-w-[720px]">
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead>Source</TableHead>
              <TableHead>Collection</TableHead>
              <TableHead>Progress</TableHead>
              <TableHead>Result</TableHead>
              <TableHead>Took</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {imports.map((imp) => (
              <TableRow key={imp.id}>
                <TableCell className="max-w-[340px]">
                  <div className="truncate" title={imp.uri}>
                    {importSource(imp.uri)} ·{" "}
                    {plural(imp.counts.listed, "video")}
                  </div>
                </TableCell>
                <TableCell>
                  <Link
                    className="font-medium hover:underline"
                    href={`/library/${encodeURIComponent(imp.collection_id)}`}
                  >
                    {names.get(imp.collection_id) ?? imp.collection_id}
                  </Link>
                </TableCell>
                <TableCell className="tabular-nums">
                  {imp.counts.indexed + imp.counts.failed} of{" "}
                  {imp.counts.queued + imp.counts.skipped_duplicate}
                </TableCell>
                <TableCell>
                  <ImportResult imp={imp} />
                </TableCell>
                <TableCell className="text-muted-foreground tabular-nums">
                  {imp.status === "running"
                    ? "running"
                    : formatDuration(
                        (Date.parse(imp.updated_at) -
                          Date.parse(imp.created_at)) /
                          1000
                      )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Card>
    </section>
  );
}

function ImportResult({ imp }: { imp: ImportRecord }) {
  const failed = imp.counts.failed + imp.counts.failed_to_queue;
  if (imp.status === "running") {
    return <StatusPill tone="info">Indexing</StatusPill>;
  }
  if (imp.status === "cancelled") {
    return <StatusPill tone="neutral">Cancelled</StatusPill>;
  }
  if (imp.status === "refused") {
    return <StatusPill tone="warning">Over the cost limit</StatusPill>;
  }
  if (imp.status === "failed" || failed > 0) {
    return (
      <StatusPill tone="warning">
        {failed > 0 ? `${failed} failed` : "Failed"}
      </StatusPill>
    );
  }
  return <StatusPill tone="success">Done · 0 failed</StatusPill>;
}

function EmptyState() {
  return (
    <Card className="items-center gap-3 px-6 py-16 text-center">
      <div className="flex size-12 items-center justify-center rounded-2xl bg-muted">
        <LibraryIcon className="size-5 text-muted-foreground" />
      </div>
      <h2 className="font-semibold text-base">No collections yet</h2>
      <p className="max-w-md text-muted-foreground text-sm">
        A collection groups videos indexed with one recipe so you can search
        them and ask the agent about all of them at once.
      </p>
      <Button asChild className="mt-2 h-10 rounded-xl px-4">
        <Link href="/library/new">
          <PlusIcon />
          New collection
        </Link>
      </Button>
    </Card>
  );
}

function ErrorState({ message }: { message: string }) {
  return (
    <Card className="items-center gap-3 px-6 py-16 text-center">
      <AlertCircleIcon className="size-6 text-destructive" />
      <h2 className="font-semibold text-base">Couldn’t load the library</h2>
      <p className="max-w-md text-muted-foreground text-sm">{message}</p>
    </Card>
  );
}
