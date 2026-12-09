"use client";

import {
  AlertCircleIcon,
  ArrowRightIcon,
  LibraryIcon,
  PlusIcon,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useSession } from "next-auth/react";
import { type ChangeEvent, type FormEvent, useCallback, useState } from "react";
import useSWR from "swr";
import {
  CellGrid,
  Chip,
  CornerBox,
  Eyebrow,
  SpecList,
  StatusPill,
  VideoThumb,
} from "@/components/ds";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useIsAdmin } from "@/hooks/use-role";
import { indexFetcher, indexPath } from "@/lib/ambient/index-client";
import type {
  Collection,
  CollectionVideo,
  CollectionVideosPage,
  ImportRecord,
} from "@/lib/ambient/index-types";
import {
  askHref,
  collectionState,
  fmtHours,
  formatDuration,
  importSource,
  plural,
  recipeChips,
  sourceLabel,
} from "./labels";
import { PageHeader, PromptField } from "./page-header";
import { RequestDataset } from "./request-dataset";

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
  // Imports and creating collections are for admins.
  const isAdmin = useIsAdmin();
  const imports = useSWR<{ data: ImportRecord[] }>(
    isAdmin ? indexPath("imports") : null,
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
  const indexing = list.some((c) => c.counts.pending > 0);

  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-8 px-4 pt-8 pb-12 md:px-10">
      <PageHeader
        actions={<HeaderActions />}
        breadcrumb={
          collections.data
            ? `Library · ${plural(list.length, "collection")}`
            : "Library"
        }
        description={
          isAdmin
            ? "Collections of indexed video. Each keeps one index recipe, so every video in it is searchable the same way."
            : "Collections of video you can search and ask questions about."
        }
        live={indexing}
        title="Library"
      />

      {collections.error ? (
        <ErrorState message={(collections.error as Error).message} />
      ) : collections.isLoading ? (
        <Skeleton className="h-96 rounded-none" />
      ) : list.length === 0 ? (
        <EmptyState />
      ) : (
        <CornerBox
          aria-label="Collections"
          className="border-0 bg-transparent"
          role="region"
        >
          <CellGrid minCell={300}>
            {list.map((c) => (
              <CollectionCell
                collection={c}
                imports={ran.filter((i) => i.collection_id === c.id)}
                key={c.id}
              />
            ))}
          </CellGrid>
        </CornerBox>
      )}

      {ran.length > 0 ? (
        <RecentImports collections={list} imports={ran.slice(0, 8)} />
      ) : null}
    </div>
  );
}

function HeaderActions() {
  const isAdmin = useIsAdmin();
  const signedIn = useSession().status === "authenticated";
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
      <form className="w-full sm:w-72" onSubmit={onSubmit}>
        <PromptField>
          <input
            aria-label="Search all collections"
            className="min-w-0 flex-1 bg-transparent text-[13px] text-foreground outline-none placeholder:text-text-faint"
            onChange={onChange}
            placeholder="Search all collections"
            value={q}
          />
        </PromptField>
      </form>
      {isAdmin ? (
        <Button asChild>
          <Link href="/library/new">
            New collection
            <ArrowRightIcon />
          </Link>
        </Button>
      ) : null}
      {signedIn && !isAdmin ? <RequestDataset /> : null}
    </>
  );
}

function TextLink({
  href,
  children,
}: {
  href: string;
  children: React.ReactNode;
}) {
  return (
    <Link
      className="group inline-flex items-center gap-1.5 text-[13px] text-text-secondary hover:text-foreground"
      href={href}
    >
      {children}
      <ArrowRightIcon className="size-3.5 transition-transform group-hover:translate-x-0.5" />
    </Link>
  );
}

function CollectionCell({
  collection: c,
  imports,
}: {
  collection: Collection;
  imports: ImportRecord[];
}) {
  // One listing per cell gives the thumbnails, the segment total and the camera count.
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
  ).replace(/^from /, "");
  // Members only ever see public collections, so the label is for admins.
  const isAdmin = useIsAdmin();
  const chips = [
    ...(isAdmin ? [c.visibility === "public" ? "Public" : "Private"] : []),
    ...recipeChips(c.index),
    ...(cameras > 1 ? [`${cameras} cameras`] : []),
  ];
  const id = encodeURIComponent(c.id);

  return (
    <article className="flex flex-col bg-panel p-5">
      <Thumbnails videos={(ready.length ? ready : videos).slice(0, 4)} />

      <div className="mt-4 flex items-center gap-2">
        <h2 className="min-w-0 flex-1 truncate font-medium text-base tracking-[-0.015em]">
          <Link className="hover:underline" href={`/library/${id}`}>
            {c.name}
          </Link>
        </h2>
        <CollectionPill collection={c} />
      </div>
      {c.description ? (
        <p className="mt-1.5 line-clamp-2 text-muted-foreground text-sm">
          {c.description}
        </p>
      ) : null}

      {state.kind === "indexing" ? (
        <div
          aria-label={`${state.done} of ${state.total} videos processed`}
          className="mt-3 h-1 bg-panel-top"
          role="img"
        >
          <div
            className="h-1 bg-brand"
            style={{
              width: `${(100 * state.done) / Math.max(1, state.total)}%`,
            }}
          />
        </div>
      ) : null}

      {isAdmin ? (
        <>
          <SpecList
            className="mt-3"
            items={[
              { k: "Videos", v: c.counts.files.toLocaleString() },
              { k: "Segments", v: data ? segments.toLocaleString() : "…" },
              ...(source ? [{ k: "Source", v: source }] : []),
            ]}
          />
          <div className="mt-3.5 flex flex-wrap gap-1.5">
            {chips.map((chip) => (
              <Chip key={chip}>{chip}</Chip>
            ))}
          </div>
        </>
      ) : (
        // People browsing want to know what is in it and whether they may use
        // it, not how it was indexed.
        <>
          <SpecList
            className="mt-3"
            items={[
              { k: "Videos", v: c.counts.files.toLocaleString() },
              { k: "Length", v: fmtHours(c.counts.duration_s) },
              ...(c.licence ? [{ k: "Licence", v: c.licence }] : []),
            ]}
          />
          {c.sample_questions.length ? (
            <ul className="mt-3 flex flex-col">
              {c.sample_questions.slice(0, 2).map((q) => (
                <li className="border-line border-t py-1.5" key={q}>
                  <Link
                    className="line-clamp-1 text-sm text-text-secondary hover:text-foreground hover:underline"
                    href={askHref(c.id, q)}
                  >
                    {q}
                  </Link>
                </li>
              ))}
            </ul>
          ) : null}
        </>
      )}

      <div className="mt-auto flex flex-wrap gap-x-5 gap-y-2 pt-5">
        {state.kind === "failed" ? (
          <TextLink href={`/library/${id}?status=failed`}>
            Review failures
          </TextLink>
        ) : null}
        <TextLink href={`/search?collection=${id}`}>Search</TextLink>
        {state.kind === "failed" || c.counts.indexed === 0 ? null : (
          <TextLink href={`/?collection=${id}`}>Ask the agent</TextLink>
        )}
      </div>
    </article>
  );
}

// Four frames from the collection's first videos, labelled by camera when the
// videos carry one. Each is the video itself, paused one second in.
function Thumbnails({ videos }: { videos: CollectionVideo[] }) {
  return (
    <div aria-hidden="true" className="grid grid-cols-4 gap-1">
      {[0, 1, 2, 3].map((i) => {
        const v = videos[i];
        const camera = v?.metadata.camera;
        return (
          <div
            className="relative aspect-[4/3] overflow-hidden rounded-sm bg-media"
            key={v?.video_id ?? i}
          >
            {v ? (
              <VideoThumb videoId={v.video_id} />
            ) : null}
            {camera === undefined || camera === null ? null : (
              <span className="dark absolute bottom-1 left-1 max-w-[calc(100%-8px)] truncate rounded-[3px] bg-media/70 px-1 font-ds-mono text-[10px] text-foreground">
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
        <StatusPill tone="live">
          Indexing {state.done}/{state.total}
        </StatusPill>
      );
    case "failed":
      return <StatusPill tone="bad">{state.failed} failed</StatusPill>;
    default:
      return <StatusPill tone="good">Indexed</StatusPill>;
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
    <section aria-labelledby="recent-imports" className="flex flex-col gap-3.5">
      <Eyebrow id="recent-imports">Recent imports</Eyebrow>
      <div className="border border-line bg-panel">
        <Table className="min-w-[720px]">
          <TableHeader>
            <TableRow className="border-line hover:bg-transparent">
              <TableHead className={TH}>Source</TableHead>
              <TableHead className={TH}>Collection</TableHead>
              <TableHead className={TH}>Progress</TableHead>
              <TableHead className={TH}>Result</TableHead>
              <TableHead className={TH}>Took</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {imports.map((imp) => (
              <TableRow className="border-line hover:bg-wash" key={imp.id}>
                <TableCell className="max-w-[340px] py-3.5">
                  <div className="truncate" title={imp.uri}>
                    {importSource(imp.uri)} ·{" "}
                    {plural(imp.counts.listed, "video")}
                  </div>
                </TableCell>
                <TableCell className="py-3.5">
                  <Link
                    className="font-medium hover:underline"
                    href={`/library/${encodeURIComponent(imp.collection_id)}`}
                  >
                    {names.get(imp.collection_id) ?? imp.collection_id}
                  </Link>
                </TableCell>
                <TableCell className="py-3.5 font-ds-mono text-text-secondary text-xs">
                  {imp.counts.indexed + imp.counts.failed} of{" "}
                  {imp.counts.queued +
                    imp.counts.skipped_duplicate +
                    (imp.counts.skipped_in_flight ?? 0)}
                </TableCell>
                <TableCell className="py-3.5">
                  <ImportResult imp={imp} />
                </TableCell>
                <TableCell className="py-3.5 font-ds-mono text-muted-foreground text-xs">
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
      </div>
    </section>
  );
}

// Mono uppercase table headers, as on the site.
const TH = "font-ds-mono font-normal text-[11px] uppercase tracking-[0.08em]";

function ImportResult({ imp }: { imp: ImportRecord }) {
  const failed = imp.counts.failed + imp.counts.failed_to_queue;
  if (imp.status === "running") {
    return <StatusPill tone="live">Indexing</StatusPill>;
  }
  if (imp.status === "cancelled") {
    return <StatusPill tone="neutral">Cancelled</StatusPill>;
  }
  if (imp.status === "refused") {
    return <StatusPill tone="bad">Over the cost limit</StatusPill>;
  }
  if (imp.status === "failed" || failed > 0) {
    return (
      <StatusPill tone="bad">
        {failed > 0 ? `${failed} failed` : "Failed"}
      </StatusPill>
    );
  }
  return <StatusPill tone="good">Done · 0 failed</StatusPill>;
}

function EmptyState() {
  const isAdmin = useIsAdmin();
  return (
    <CornerBox className="flex flex-col items-center gap-3 px-6 py-16 text-center">
      <LibraryIcon className="size-5 text-muted-foreground" />
      <h2 className="font-medium text-base tracking-[-0.015em]">
        No collections yet
      </h2>
      <p className="max-w-md text-muted-foreground text-sm">
        A collection groups videos indexed with one recipe so you can search
        them and ask the agent about all of them at once.
      </p>
      {isAdmin ? (
        <Button asChild className="mt-2">
          <Link href="/library/new">
            <PlusIcon />
            New collection
          </Link>
        </Button>
      ) : null}
    </CornerBox>
  );
}

function ErrorState({ message }: { message: string }) {
  return (
    <CornerBox className="flex flex-col items-center gap-3 px-6 py-16 text-center">
      <AlertCircleIcon className="size-5 text-bad" />
      <h2 className="font-medium text-base tracking-[-0.015em]">
        Couldn’t load the library
      </h2>
      <p className="max-w-md text-muted-foreground text-sm">{message}</p>
    </CornerBox>
  );
}
