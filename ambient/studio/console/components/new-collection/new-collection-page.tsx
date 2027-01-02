"use client";

import {
  AlertCircleIcon,
  ArrowRightIcon,
  CheckIcon,
  Loader2Icon,
  UploadIcon,
  XIcon,
} from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import {
  type ChangeEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import useSWR from "swr";
import {
  CellGrid,
  Chip,
  CornerBox,
  Eyebrow,
  SpecList,
  StatusPill,
} from "@/components/ds";
import { formatDuration, plural } from "@/components/library/labels";
import { PageHeader } from "@/components/library/page-header";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Progress } from "@/components/ui/progress";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import {
  IndexApiError,
  indexApi,
  indexFetcher,
  indexPath,
} from "@/lib/ambient/index-client";
import type {
  Collection,
  EstimateRequest,
  ImportMapping,
  ImportPreview,
  IndexCapabilities,
  IndexRecipe,
  Segmenter,
  SegmentTask,
} from "@/lib/ambient/index-types";
import {
  isMetadataFile,
  type MetadataSheet,
  metadataFor,
  parseMetadata,
} from "@/lib/ambient/upload-metadata";
import { type MappingChoice, MappingReview } from "./mapping-review";
import { cn } from "@/lib/utils";
import { TaskFieldsPicker } from "./task-fields-picker";
import {
  bucketUri,
  fileDuration,
  folderUri,
  hfUri,
  importYouTubeLink,
  parseEpisodes,
  SOURCES,
  type SourceKind,
  uploadFile,
  youtubeLinks,
} from "./sources";

type Preset = "general" | "actions" | "talks";
const PRESETS: { id: Preset; label: string; hint: string }[] = [
  {
    hint: "Fixed 45 s segments, captions, caption embedding. Cheapest.",
    id: "general",
    label: "General",
  },
  {
    hint: "A model cuts the video at each action. For robot and how-to footage.",
    id: "actions",
    label: "Actions",
  },
  {
    hint: "Shot cuts plus a speech transcript.",
    id: "talks",
    label: "Talks and meetings",
  },
];

// How long the form waits for the engine to list a source before it moves on
// (a large plain dataset can take minutes; the import goes on either way).
const LISTING_WAIT_MS = 20_000;

const SEGMENTER_NAMES: Record<Segmenter, string> = {
  fixed: "Fixed length",
  shots: "Shot cuts",
  tempora_glm: "Tempora on GLM (Fireworks)",
  tempora_modal: "Tempora (Modal endpoint)",
  vlm: "Vision model",
};

function presetRecipe(p: Preset, caps?: IndexCapabilities): IndexRecipe {
  const ok = (id: Segmenter) =>
    caps?.segmenters.find((s) => s.id === id)?.available;
  const images = caps?.embedding.takes_images ?? true;
  const speech = caps?.transcribe.available ?? false;
  if (p === "actions") {
    const seg: Segmenter = ok("tempora_modal")
      ? "tempora_modal"
      : ok("vlm")
        ? "vlm"
        : "shots";
    return {
      embedding_input: images ? "frames" : "text",
      segment_seconds: 45,
      segmenter: seg,
      transcribe: false,
    };
  }
  if (p === "talks") {
    return {
      embedding_input: "text",
      segment_seconds: 45,
      segmenter: "shots",
      transcribe: speech,
    };
  }
  return {
    embedding_input: "text",
    segment_seconds: 45,
    segmenter: "fixed",
    transcribe: speech,
  };
}

function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

// New collection (or, with ?collection=<id>, more videos for an existing one):
// pick a source, set the recipe, see the cost, then create and index.
export function NewCollectionPage() {
  const router = useRouter();
  const sp = useSearchParams();
  const addTo = sp.get("collection");
  const { data: existing } = useSWR<Collection>(
    addTo ? indexPath(`collections/${encodeURIComponent(addTo)}`) : null,
    indexFetcher
  );
  const { data: caps } = useSWR<IndexCapabilities>(
    indexPath("index/capabilities"),
    indexFetcher
  );

  const [name, setName] = useState("");
  const [source, setSource] = useState<SourceKind>("hf");
  const [hf, setHf] = useState("");
  // The person's own Hugging Face token, for gated or private datasets, once
  // they apply it. Sent with this import's preview and start only.
  const [hfToken, setHfToken] = useState("");
  const [bucket, setBucket] = useState("");
  const [folder, setFolder] = useState("");
  const [glob, setGlob] = useState("");
  const [ytText, setYtText] = useState("");
  const [files, setFiles] = useState<{ file: File; duration: number | null }[]>(
    []
  );
  // A metadata file picked with the videos: each video's fields, by file name.
  const [sheet, setSheet] = useState<MetadataSheet | null>(null);
  const [episodes, setEpisodes] = useState("");
  const [cameras, setCameras] = useState<string[] | null>(null);
  const [tasks, setTasks] = useState<string[] | null>(null);
  // How many videos to bring in (empty: all of them).
  const [limit, setLimit] = useState("");
  // The dataset's mapping: the engine's proposal, the person's edits to it,
  // and their decision. Nothing is applied until they choose to.
  const [proposal, setProposal] = useState<ImportPreview | null>(null);
  const [mapEdit, setMapEdit] = useState<ImportMapping | null>(null);
  const [mapChoice, setMapChoice] = useState<MappingChoice>("apply");
  // Folders to import; null is all of them, an empty list none.
  const [groups, setGroups] = useState<string[] | null>(null);
  // Splits to import; null is all of them.
  const [splits, setSplits] = useState<string[] | null>(null);

  const [preset, setPreset] = useState<Preset>("actions");
  const [recipe, setRecipe] = useState<IndexRecipe>({});
  const [advanced, setAdvanced] = useState(false);
  // The recipe follows the chosen preset until the person edits a stage.
  useEffect(() => {
    if (caps) {
      setRecipe(presetRecipe(preset, caps));
    }
  }, [preset, caps]);
  const patch = useCallback(
    (p: Partial<IndexRecipe>) => setRecipe((r) => ({ ...r, ...p })),
    []
  );

  const uri =
    source === "hf"
      ? hfUri(hf)
      : source === "bucket"
        ? bucketUri(bucket)
        : source === "folder"
          ? folderUri(folder)
          : null;
  const links = useMemo(() => youtubeLinks(ytText), [ytText]);
  const episodeList = parseEpisodes(episodes);
  const options = useMemo(() => {
    const o: {
      episodes?: number[];
      cameras?: string[];
      tasks?: string[];
      splits?: string[];
      groups?: string[];
    } = {};
    if (groups?.length) {
      o.groups = groups;
    }
    if (splits) {
      o.splits = splits;
    }
    if (episodeList) {
      o.episodes = episodeList;
    }
    if (cameras) {
      o.cameras = cameras;
    }
    if (tasks) {
      o.tasks = tasks;
    }
    return Object.keys(o).length ? o : undefined;
  }, [episodeList, cameras, tasks, splits, groups]);

  // The listing preview: only when the source itself changes (listing can be slow).
  const limitN = Math.max(0, Math.floor(Number(limit))) || undefined;
  const mapping: ImportMapping | undefined =
    mapChoice === "skip"
      ? { preset: "files", tables: [], videos: {} }
      : (mapEdit ?? undefined);
  const token = source === "hf" && hfToken ? hfToken : undefined;
  const listKey = uri
    ? JSON.stringify({
        glob: glob || undefined,
        hf_token: token,
        limit: limitN,
        mapping,
        options,
        uri,
      })
    : null;
  const debouncedListKey = useDebounced(listKey, 600);
  const preview = useSWR<ImportPreview>(
    debouncedListKey ? ["preview", debouncedListKey, addTo] : null,
    () =>
      indexApi.estimate({
        ...(JSON.parse(debouncedListKey as string) as EstimateRequest),
        collection_id: addTo ?? undefined,
      }),
    { revalidateOnFocus: false, shouldRetryOnError: false }
  );
  // Reset camera/task picks and the mapping when the source changes.
  useEffect(() => {
    setCameras(null);
    setTasks(null);
    setEpisodes("");
    setSplits(null);
    setGroups(null);
    setProposal(null);
    setMapEdit(null);
    setMapChoice("apply");
  }, [uri]);
  useEffect(() => {
    if (preview.data?.mapping_source === "proposed") {
      setProposal(preview.data);
    }
  }, [preview.data]);
  // What the review shows: the edited mapping's preview once it is back, else
  // the proposal. Declining keeps the proposal on screen to change one's mind.
  const edited =
    preview.data?.mapping_source === "given" &&
    preview.data.mapping?.preset !== "files"
      ? preview.data
      : null;
  const review = mapChoice === "skip" ? proposal : (edited ?? proposal);
  // A dataset with a mapping to show: the import button then says what it brings.
  const mapped =
    Boolean(proposal?.mapping_needs_confirmation) && mapChoice === "apply";
  const noneChosen = mapped && groups?.length === 0;

  // What to price: uploads by their real durations, YouTube links as unknown
  // lengths (the engine assumes 2 min), a listed source by its video count and
  // total footage (a large dataset has far too many videos to send one by one).
  const pricing = useMemo((): {
    count: number;
    body: Pick<EstimateRequest, "durations" | "videos" | "total_seconds">;
  } | null => {
    if (source === "upload") {
      return files.length
        ? {
            body: { durations: files.map((f) => f.duration) },
            count: files.length,
          }
        : null;
    }
    if (source === "youtube") {
      return links.length
        ? { body: { durations: links.map(() => null) }, count: links.length }
        : null;
    }
    const p = preview.data;
    if (!p || p.counts.listed === 0) {
      return null;
    }
    return {
      body: { total_seconds: p.estimate.duration_s, videos: p.counts.listed },
      count: p.counts.listed,
    };
  }, [source, files, links, preview.data]);
  const priceBody = useDebounced(
    pricing
      ? JSON.stringify({ ...pricing.body, index: addTo ? undefined : recipe })
      : null,
    350
  );
  const price = useSWR<ImportPreview>(
    priceBody ? ["price", priceBody, addTo] : null,
    () =>
      indexApi.estimate({
        ...(JSON.parse(priceBody as string) as EstimateRequest),
        collection_id: addTo ?? undefined,
      }),
    { keepPreviousData: true, revalidateOnFocus: false }
  );

  const count = pricing?.count ?? 0;
  const footage = price.data?.estimate.duration_s ?? 0;
  const cost = price.data?.estimate.cost_usd;
  const ready =
    count > 0 &&
    (addTo ? Boolean(existing) : name.trim().length > 0) &&
    !price.isLoading &&
    !noneChosen;

  const [busy, setBusy] = useState<null | {
    label: string;
    done: number;
    total: number;
  }>(null);
  const [error, setError] = useState<string | null>(null);

  const submit = useCallback(
    async (startIndexing: boolean) => {
      setError(null);
      try {
        let collectionId = addTo;
        if (!collectionId) {
          setBusy({ done: 0, label: "Creating the collection", total: 1 });
          const c = await indexApi.createCollection({
            index: recipe,
            name: name.trim(),
          });
          collectionId = c.id;
        }
        if (startIndexing && collectionId) {
          if (uri) {
            setBusy({ done: 0, label: "Starting the import", total: 1 });
            const imp = await indexApi.createImport({
              collection_id: collectionId,
              glob: glob || undefined,
              limit: limitN,
              // Only a mapping the person accepted is applied.
              mapping:
                mapChoice === "apply"
                  ? (mapEdit ?? proposal?.mapping)
                  : undefined,
              // A guard, not a budget: refuse if listing finds far more than shown.
              max_cost_usd:
                cost === undefined
                  ? undefined
                  : Math.round((cost * 1.25 + 0.05) * 100) / 100,
              hf_token: token,
              options,
              uri,
            });
            if (imp.status === "refused") {
              throw new Error(
                imp.errors[0]?.message ?? "The import was refused."
              );
            }
            // The engine lists the source after it answers, and only then can
            // it refuse the import (over the cost limit) or fail to read the
            // source. Wait a little for that, so it isn't missed; a refused or
            // failed import opens on the Imports tab, which says why.
            let rec = imp;
            const until = Date.now() + LISTING_WAIT_MS;
            while (
              rec.status === "running" &&
              rec.listing &&
              Date.now() < until
            ) {
              setBusy({ done: 0, label: "Listing the source", total: 1 });
              await new Promise((r) => setTimeout(r, 1000));
              rec = await indexApi.getImport(rec.id);
            }
            if (rec.status === "refused" || rec.status === "failed") {
              router.push(
                `/library/${encodeURIComponent(collectionId)}?tab=imports`
              );
              return;
            }
          } else if (source === "upload") {
            for (let i = 0; i < files.length; i++) {
              setBusy({
                done: i,
                label: `Uploading ${files[i].file.name}`,
                total: files.length,
              });
              await uploadFile(
                files[i].file,
                collectionId,
                (f) =>
                  setBusy({
                    done: i + f,
                    label: `Uploading ${files[i].file.name}`,
                    total: files.length,
                  }),
                metadataFor(sheet, files[i].file.name)
              );
            }
          } else if (source === "youtube") {
            for (let i = 0; i < links.length; i++) {
              setBusy({
                done: i,
                label: "Adding YouTube links",
                total: links.length,
              });
              await importYouTubeLink(links[i], collectionId);
            }
          }
        }
        router.push(`/library/${encodeURIComponent(collectionId as string)}`);
      } catch (e) {
        setError((e as Error).message);
        setBusy(null);
      }
    },
    [
      addTo,
      cost,
      limitN,
      mapChoice,
      mapEdit,
      proposal,
      files,
      glob,
      links,
      name,
      options,
      recipe,
      router,
      sheet,
      source,
      token,
      uri,
    ]
  );
  // Hugging Face answered that a token may help (gated, private, or the
  // applied token was refused): offer the token field.
  const previewCode =
    preview.error instanceof IndexApiError ? preview.error.code : undefined;
  const showToken =
    source === "hf" &&
    (Boolean(hfToken) ||
      previewCode === "hf_gated" ||
      previewCode === "hf_not_found" ||
      previewCode === "hf_token_refused");
  const dataset = uri?.startsWith("hf://datasets/")
    ? uri.slice("hf://datasets/".length).split("/").slice(0, 2).join("/")
    : null;

  const title = addTo
    ? `Add videos to ${existing?.name ?? "collection"}`
    : "New collection";
  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-7 px-4 pt-8 pb-12 md:px-10">
      <PageHeader
        breadcrumb={
          <>
            <Link href="/library">Library</Link>
            {addTo && existing ? (
              <>
                {" / "}
                <Link href={`/library/${encodeURIComponent(addTo)}`}>
                  {existing.name}
                </Link>
              </>
            ) : null}{" "}
            / {addTo ? "Add videos" : "New collection"}
          </>
        }
        description={
          addTo
            ? "Pick where the videos come from. They are indexed with this collection's recipe."
            : "Pick where the videos come from, then how to index them. You see the cost before anything runs."
        }
        title={title}
      />

      <div className="flex flex-wrap items-start gap-6">
        <div className="flex min-w-0 flex-[999_1_520px] flex-col gap-5">
          <Section
            hint="More videos can be added later, from any source."
            num="01"
            title={addTo ? "Source" : "Name and source"}
          >
            {addTo ? null : (
              <Field label="Name">
                <input
                  className={INPUT}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. Robot tasks, March keynotes"
                  value={name}
                />
              </Field>
            )}
            <CellGrid aria-label="Source" minCell={140} role="radiogroup">
              {SOURCES.map((s) => (
                <Choice
                  checked={source === s.id}
                  hint={s.hint}
                  key={s.id}
                  label={s.label}
                  onSelect={() => setSource(s.id)}
                />
              ))}
            </CellGrid>

            {source === "hf" ? (
              <Field
                hint="owner/name, or the dataset's huggingface.co link"
                label="Dataset"
              >
                <input
                  className={cn(INPUT, "font-ds-mono text-[13px]")}
                  onChange={(e) => setHf(e.target.value)}
                  placeholder="lerobot/aloha_static_cups_open"
                  value={hf}
                />
              </Field>
            ) : null}
            {showToken ? (
              <HfTokenField
                applied={hfToken}
                dataset={dataset}
                onApply={setHfToken}
              />
            ) : null}
            {source === "bucket" ? (
              <BucketFields
                bucket={bucket}
                glob={glob}
                setBucket={setBucket}
                setGlob={setGlob}
              />
            ) : null}
            {source === "folder" ? (
              <div className="flex flex-wrap gap-4">
                <Field
                  className="flex-[2_1_280px]"
                  hint="An absolute path on the machine running the engine"
                  label="Folder"
                >
                  <input
                    className={cn(INPUT, "font-ds-mono text-[13px]")}
                    onChange={(e) => setFolder(e.target.value)}
                    placeholder="/data/videos"
                    value={folder}
                  />
                </Field>
                <Field
                  className="flex-[1_1_140px]"
                  hint="Optional"
                  label="Files"
                >
                  <input
                    className={cn(INPUT, "font-ds-mono text-[13px]")}
                    onChange={(e) => setGlob(e.target.value)}
                    placeholder="**/*.mp4"
                    value={glob}
                  />
                </Field>
              </div>
            ) : null}
            {source === "youtube" ? (
              <Field
                hint={
                  links.length
                    ? `${plural(links.length, "link")} found`
                    : "Paste one or more links"
                }
                label="Links"
              >
                <textarea
                  className={cn(
                    INPUT,
                    "h-auto min-h-24 py-2 font-ds-mono text-[13px]"
                  )}
                  onChange={(e) => setYtText(e.target.value)}
                  placeholder="https://www.youtube.com/watch?v=…"
                  rows={4}
                  value={ytText}
                />
              </Field>
            ) : null}
            {source === "upload" ? (
              <UploadPicker
                files={files}
                setFiles={setFiles}
                setSheet={setSheet}
                sheet={sheet}
              />
            ) : null}

            {uri ? (
              <SourcePreview
                cameras={cameras}
                episodes={episodes}
                error={preview.error ? (preview.error as Error).message : null}
                // The mapping review lists the fields while one is on the table.
                hideFields={Boolean(review) && mapChoice !== "skip"}
                loading={preview.isLoading || listKey !== debouncedListKey}
                preview={preview.data}
                setCameras={setCameras}
                setEpisodes={setEpisodes}
                setTasks={setTasks}
                tasks={tasks}
              />
            ) : null}
            {uri && review && proposal?.mapping && !preview.error ? (
              <MappingReview
                base={proposal.mapping}
                choice={mapChoice}
                groups={groups}
                onChange={setMapEdit}
                onChoice={setMapChoice}
                onGroups={setGroups}
                onSplits={setSplits}
                preview={review}
                splits={splits}
              />
            ) : null}
            {uri && !proposal?.mapping_needs_confirmation ? (
              <SplitPicker
                all={preview.data?.splits ?? review?.splits ?? {}}
                chosen={splits}
                onChange={setSplits}
              />
            ) : null}
            {uri && preview.data?.counts.listed ? (
              <Field
                className="max-w-48"
                hint="Empty imports all of them."
                label="Videos to import"
              >
                <input
                  className={INPUT}
                  inputMode="numeric"
                  onChange={(e) => setLimit(e.target.value.replace(/\D/g, ""))}
                  placeholder="All"
                  value={limit}
                />
              </Field>
            ) : null}
          </Section>

          {addTo ? null : (
            <Section
              hint="Start from a preset, then change any stage. The recipe applies to every video in the collection."
              num="02"
              title="Index recipe"
            >
              <CellGrid aria-label="Preset" minCell={180} role="radiogroup">
                {PRESETS.map((p) => (
                  <Choice
                    checked={preset === p.id}
                    hint={p.hint}
                    key={p.id}
                    label={p.label}
                    onSelect={() => setPreset(p.id)}
                  />
                ))}
              </CellGrid>
              <RecipeRows
                caps={caps}
                examples={(preview.data ?? review)?.examples}
                patch={patch}
                recipe={recipe}
              />
              <button
                aria-expanded={advanced}
                className="self-start py-1 text-[13px] text-text-secondary underline underline-offset-[3px] hover:text-foreground"
                onClick={() => setAdvanced((a) => !a)}
                type="button"
              >
                {advanced
                  ? "Hide advanced settings"
                  : "Advanced: segment length, longest segment"}
              </button>
              {advanced ? <Advanced patch={patch} recipe={recipe} /> : null}
            </Section>
          )}
        </div>

        <CornerBox className="flex w-full min-w-0 flex-[1_1_300px] flex-col gap-4 border-line-strong p-5 lg:sticky lg:top-6 lg:max-w-[360px]">
          <div className="flex items-baseline gap-3">
            <Eyebrow className="text-brand-text">{addTo ? "02" : "03"}</Eyebrow>
            <h2 className="font-medium text-base tracking-[-0.015em]">
              Review
            </h2>
          </div>
          <SpecList
            items={[
              { k: "Videos", v: count ? count.toLocaleString() : "—" },
              { k: "Footage", v: footage ? formatDuration(footage) : "—" },
              {
                k: "At a time",
                v: caps?.index_concurrency
                  ? String(caps.index_concurrency)
                  : "—",
              },
              ...(price.data && count
                ? Object.entries(price.data.estimate.breakdown)
                    .filter(([, v]) => v > 0)
                    .map(([k, v]) => ({ k, v: `$${v.toFixed(2)}` }))
                : []),
            ]}
          />
          <div className="flex items-baseline justify-between gap-3 border-line-strong border-t pt-3">
            <Eyebrow>Estimated cost</Eyebrow>
            <span className="font-medium text-[30px] tabular-nums tracking-[-0.035em]">
              {price.isLoading && !price.data ? (
                <Loader2Icon className="size-5 animate-spin text-muted-foreground" />
              ) : cost === undefined || !count ? (
                "—"
              ) : (
                `≈ $${cost < 0.01 ? "0.01" : cost.toFixed(2)}`
              )}
            </span>
          </div>
          {price.data && count ? (
            <p className="text-muted-foreground text-xs leading-relaxed">
              {price.data.estimate.assumptions}
            </p>
          ) : null}
          {error ? (
            <p
              className="flex gap-2 rounded-md border border-line bg-panel-raised px-3 py-2 font-ds-mono text-[12px] text-bad"
              role="alert"
            >
              <AlertCircleIcon className="mt-0.5 size-3.5 shrink-0" />
              <span className="min-w-0 break-words">{error}</span>
            </p>
          ) : null}
          {busy ? (
            <div className="flex flex-col gap-2 text-[13px]">
              <span className="flex items-center gap-2">
                <Loader2Icon className="size-4 animate-spin" />
                {busy.label}
                {busy.total > 1
                  ? ` (${Math.floor(busy.done) + 1} of ${busy.total})`
                  : "…"}
              </span>
              <Progress value={(100 * busy.done) / Math.max(1, busy.total)} />
            </div>
          ) : null}
          <Button
            className="h-10"
            disabled={!ready || Boolean(busy)}
            onClick={() => submit(true)}
          >
            {noneChosen
              ? "Tick a folder to import"
              : mapped && count
                ? `${addTo ? "Import" : "Create and import"} ${plural(count, "video")}`
                : addTo
                  ? "Add and start indexing"
                  : "Create and start indexing"}
            <ArrowRightIcon />
          </Button>
          {addTo ? null : (
            <Button
              className="h-10"
              disabled={!name.trim() || Boolean(busy)}
              onClick={() => submit(false)}
              variant="outline"
            >
              Create, add videos later
            </Button>
          )}
          <ul className="flex list-disc flex-col gap-1 pl-4 text-muted-foreground text-xs">
            <li>Indexing runs in the background. You can leave this page.</li>
            <li>Each video becomes searchable as soon as it finishes.</li>
            {addTo ? null : (
              <li>
                Changing the segmenter or embedding later re-indexes the
                collection.
              </li>
            )}
          </ul>
        </CornerBox>
      </div>
    </div>
  );
}

const INPUT =
  "h-[38px] w-full rounded-md border border-line-strong bg-background px-3 text-sm outline-none placeholder:text-text-faint focus-visible:ring-[3px] focus-visible:ring-ring/30";

function Section({
  num,
  title,
  hint,
  children,
}: {
  num: string;
  title: string;
  hint: string;
  children: React.ReactNode;
}) {
  return (
    <section className="border border-line bg-panel">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 border-line border-b px-5 py-4">
        <Eyebrow className="text-brand-text">{num}</Eyebrow>
        <h2 className="font-medium text-base tracking-[-0.015em]">{title}</h2>
        <p className="basis-full text-[13px] text-muted-foreground">{hint}</p>
      </div>
      <div className="flex flex-col gap-4 p-5">{children}</div>
    </section>
  );
}

// A Hugging Face access token for one gated or private dataset. It is sent with
// the preview and the import only: the engine uses it to list and download the
// dataset and discards it when the import has queued every video.
function HfTokenField({
  applied,
  dataset,
  onApply,
}: {
  applied: string;
  dataset: string | null;
  // Called with the token to use, or "" to stop using one.
  onApply: (token: string) => void;
}) {
  const [draft, setDraft] = useState(applied);
  const changed = draft.trim() !== applied;
  const apply = useCallback(() => onApply(draft.trim()), [draft, onApply]);
  const clear = useCallback(() => {
    setDraft("");
    onApply("");
  }, [onApply]);
  const edit = useCallback(
    (e: ChangeEvent<HTMLInputElement>) => setDraft(e.target.value),
    []
  );
  const enter = useCallback(
    (e: React.KeyboardEvent<HTMLInputElement>) => {
      if (e.key === "Enter" && draft.trim() && changed) {
        e.preventDefault();
        apply();
      }
    },
    [apply, changed, draft]
  );
  return (
    <div className="flex flex-col gap-1.5">
      <Eyebrow>Hugging Face token (optional)</Eyebrow>
      <div className="flex gap-2">
        <input
          aria-label="Hugging Face token"
          autoComplete="off"
          className={cn(INPUT, "font-ds-mono text-[13px]")}
          name="hf-token"
          onChange={edit}
          onKeyDown={enter}
          placeholder="hf_…"
          spellCheck={false}
          type="password"
          value={draft}
        />
        {applied && !changed ? (
          <Button onClick={clear} type="button" variant="outline">
            Remove
          </Button>
        ) : (
          <Button
            disabled={!draft.trim()}
            onClick={apply}
            type="button"
            variant="outline"
          >
            Use token
          </Button>
        )}
      </div>
      <span className="text-muted-foreground text-xs">
        {dataset ? (
          <>
            Accept the dataset&apos;s terms on{" "}
            <a
              className="text-brand-text underline-offset-2 hover:underline"
              href={`https://huggingface.co/datasets/${dataset}`}
              rel="noopener noreferrer"
              target="_blank"
            >
              its page
            </a>
            , then use a read token from the same account (
          </>
        ) : (
          "A read token from an account with access ("
        )}
        <a
          className="text-brand-text underline-offset-2 hover:underline"
          href="https://huggingface.co/settings/tokens"
          rel="noopener noreferrer"
          target="_blank"
        >
          huggingface.co/settings/tokens
        </a>
        ). It is used for this import only and is not saved with the collection.
      </span>
    </div>
  );
}

function Field({
  label,
  hint,
  className,
  children,
}: {
  label: string;
  hint?: React.ReactNode;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <label className={cn("flex flex-col gap-1.5", className)}>
      <Eyebrow>{label}</Eyebrow>
      {children}
      {hint ? (
        <span className="text-muted-foreground text-xs">{hint}</span>
      ) : null}
    </label>
  );
}

// One option in a cell grid (sources, presets). The chosen one gets a wash,
// an orange top edge and the live dot: the accent marks the selection.
function Choice({
  checked,
  label,
  hint,
  onSelect,
}: {
  checked: boolean;
  label: string;
  hint: string;
  onSelect: () => void;
}) {
  return (
    <button
      aria-checked={checked}
      className={cn(
        "flex min-h-[72px] flex-col items-start gap-0.5 px-3.5 py-3 text-left outline-none transition-colors focus-visible:ring-[3px] focus-visible:ring-ring/40 focus-visible:ring-inset",
        checked
          ? "bg-wash shadow-[inset_0_2px_0_var(--color-brand)]"
          : "bg-panel hover:bg-wash"
      )}
      onClick={onSelect}
      role="radio"
      type="button"
    >
      <span className="flex items-center gap-2 font-medium text-[13.5px]">
        {label}
        {checked ? (
          <span
            aria-hidden="true"
            className="size-1.5 rounded-full bg-brand shadow-[0_0_0_3px_var(--color-brand-soft)]"
          />
        ) : null}
      </span>
      <span className="text-muted-foreground text-xs">{hint}</span>
    </button>
  );
}

function BucketFields({
  bucket,
  glob,
  setBucket,
  setGlob,
}: {
  bucket: string;
  glob: string;
  setBucket: (v: string) => void;
  setGlob: (v: string) => void;
}) {
  return (
    <div className="flex flex-wrap gap-4">
      <Field
        className="flex-[2_1_280px]"
        hint="Uses the credentials configured on the engine"
        label="Location"
      >
        <input
          className={cn(INPUT, "font-ds-mono text-[13px]")}
          onChange={(e) => setBucket(e.target.value)}
          placeholder="s3://bucket/prefix"
          value={bucket}
        />
      </Field>
      <Field className="flex-[1_1_140px]" hint="Optional" label="Files">
        <input
          className={cn(INPUT, "font-ds-mono text-[13px]")}
          onChange={(e) => setGlob(e.target.value)}
          placeholder="*.mp4"
          value={glob}
        />
      </Field>
    </div>
  );
}

function UploadPicker({
  files,
  setFiles,
  sheet,
  setSheet,
}: {
  files: { file: File; duration: number | null }[];
  setFiles: (f: { file: File; duration: number | null }[]) => void;
  sheet: MetadataSheet | null;
  setSheet: (s: MetadataSheet | null) => void;
}) {
  const ref = useRef<HTMLInputElement>(null);
  const onPick = useCallback(
    async (e: ChangeEvent<HTMLInputElement>) => {
      const all = [...(e.target.files ?? [])];
      // A metadata file picked with the videos gives them their fields.
      const metaFile = all.find((f) => isMetadataFile(f.name));
      if (metaFile) {
        setSheet(parseMetadata(metaFile.name, await metaFile.text()));
      }
      const picked = all.filter(
        (f) =>
          f.type.startsWith("video/") || /\.(mp4|mov|mkv|webm)$/i.test(f.name)
      );
      const withDur = await Promise.all(
        picked.map(async (file) => ({
          duration: await fileDuration(file),
          file,
        }))
      );
      setFiles([...files, ...withDur]);
      e.target.value = "";
    },
    [files, setFiles, setSheet]
  );
  const matched = sheet
    ? files.filter((f) => metadataFor(sheet, f.file.name)).length
    : 0;
  return (
    <div className="flex flex-col gap-3">
      <input
        accept="video/*,.jsonl,.ndjson,.json,.csv"
        className="hidden"
        multiple
        onChange={onPick}
        ref={ref}
        type="file"
      />
      <Button
        className="self-start"
        onClick={() => ref.current?.click()}
        variant="outline"
      >
        <UploadIcon />
        Choose videos
      </Button>
      <p className="text-muted-foreground text-xs leading-relaxed">
        To give the videos metadata, pick a <code>.jsonl</code>,{" "}
        <code>.json</code> or <code>.csv</code> file with them: one record per
        video, naming it in a <code>file</code> column. Its other fields become
        the video&apos;s metadata, for filters and search.
      </p>
      {sheet ? (
        <div className="flex items-start gap-3 border border-line bg-panel-raised px-3 py-2 text-[13px]">
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="truncate">
              <span className="font-medium">{sheet.name}</span>
              {files.length
                ? ` — fields for ${matched} of ${files.length} videos`
                : ` — ${sheet.byFile.size} records`}
            </span>
            {sheet.fields.length ? (
              <span className="truncate font-ds-mono text-[11.5px] text-muted-foreground">
                {sheet.fields.join(", ")}
              </span>
            ) : null}
            {files.length && matched < files.length ? (
              <span className="text-muted-foreground text-xs">
                {files.length - matched} video
                {files.length - matched === 1 ? " has" : "s have"} no record in
                it and will upload without metadata.
              </span>
            ) : null}
            {sheet.problems.length ? (
              <span className="text-bad text-xs">
                {sheet.problems.length} record
                {sheet.problems.length === 1 ? "" : "s"} could not be read:{" "}
                {sheet.problems[0]}
              </span>
            ) : null}
          </div>
          <button
            aria-label={`Remove ${sheet.name}`}
            className="rounded-sm p-1 text-muted-foreground hover:bg-wash hover:text-foreground"
            onClick={() => setSheet(null)}
            type="button"
          >
            <XIcon className="size-3.5" />
          </button>
        </div>
      ) : null}
      {files.length ? (
        <ul className="flex max-h-56 flex-col overflow-y-auto border border-line bg-background text-[13px]">
          {files.map((f, i) => (
            <li
              className="flex items-center gap-3 border-t px-3 py-2 first:border-t-0"
              key={`${f.file.name}-${i}`}
            >
              <span className="min-w-0 flex-1 truncate">{f.file.name}</span>
              <span className="text-muted-foreground tabular-nums">
                {f.duration ? formatDuration(f.duration) : "—"}
              </span>
              <button
                aria-label={`Remove ${f.file.name}`}
                className="rounded-sm p-1 text-muted-foreground hover:bg-wash hover:text-foreground"
                onClick={() => setFiles(files.filter((_, j) => j !== i))}
                type="button"
              >
                <XIcon className="size-3.5" />
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-muted-foreground text-xs">
          Videos upload when you create the collection.
        </p>
      )}
    </div>
  );
}

// Which of the source's splits to import. Shown only when it has more than one.
function SplitPicker({
  all,
  chosen,
  onChange,
}: {
  all: Record<string, number>;
  chosen: string[] | null;
  onChange: (next: string[] | null) => void;
}) {
  const names = Object.keys(all);
  if (names.length < 2) {
    return null;
  }
  const cur = chosen ?? names;
  return (
    <fieldset className="flex min-w-0 flex-col gap-1.5">
      <legend className="pb-1.5 font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
        Splits to import
      </legend>
      <div className="flex flex-wrap gap-x-5 gap-y-1">
        {names.map((n) => (
          <label
            className="flex min-h-7 items-center gap-2 text-[13px]"
            key={n}
          >
            <Checkbox
              checked={cur.includes(n)}
              onCheckedChange={() => {
                const next = cur.includes(n)
                  ? cur.filter((x) => x !== n)
                  : [...cur, n];
                // None ticked would import nothing: treat it as all.
                onChange(
                  next.length === 0 || next.length === names.length
                    ? null
                    : next
                );
              }}
            />
            {n}
            <span className="font-ds-mono text-[11px] text-muted-foreground">
              {all[n].toLocaleString()}
            </span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}

// The episodes box takes episode numbers, not a count, so say what it read:
// "50" is episode #50, and the first 50 are "0-49".
function episodesHint(text: string): React.ReactNode {
  if (!text.trim()) {
    return "Numbers and ranges, e.g. 0-49 for the first 50. Empty for all.";
  }
  const list = parseEpisodes(text);
  if (!list) {
    return (
      <span className="text-bad">
        Use episode numbers and ranges, e.g. 0-49, 120.
      </span>
    );
  }
  if (list.length <= 5) {
    const ids = list
      .sort((a, b) => a - b)
      .map((n) => `#${n}`)
      .join(", ");
    return `${plural(list.length, "episode")}: ${ids}`;
  }
  return plural(list.length, "episode");
}

function SourcePreview({
  preview,
  loading,
  error,
  hideFields,
  episodes,
  setEpisodes,
  cameras,
  setCameras,
  tasks,
  setTasks,
}: {
  preview?: ImportPreview;
  loading: boolean;
  error: string | null;
  hideFields?: boolean;
  episodes: string;
  setEpisodes: (v: string) => void;
  cameras: string[] | null;
  setCameras: (v: string[] | null) => void;
  tasks: string[] | null;
  setTasks: (v: string[] | null) => void;
}) {
  const [allCams, setAllCams] = useState<string[]>([]);
  const [allTasks, setAllTasks] = useState<string[]>([]);
  // Remember the full lists from the first unfiltered listing, so unticking a
  // camera doesn't make it disappear from the choices.
  useEffect(() => {
    const cams = preview?.metadata.camera?.values.map((v) => v.value) ?? [];
    const tks = preview?.metadata.task?.values.map((v) => v.value) ?? [];
    if (cams.length > allCams.length) {
      setAllCams(cams);
    }
    if (tks.length > allTasks.length) {
      setAllTasks(tks);
    }
  }, [preview, allCams.length, allTasks.length]);
  const lerobot = preview?.detected?.startsWith("LeRobot");
  const toggle = (list: string[] | null, all: string[], value: string) => {
    const cur = list ?? all;
    const next = cur.includes(value)
      ? cur.filter((x) => x !== value)
      : [...cur, value];
    return next.length === all.length ? null : next;
  };

  if (error) {
    return (
      <p className="flex gap-2 rounded-md border border-line bg-panel-raised px-3 py-2.5 font-ds-mono text-[12px] text-bad">
        <AlertCircleIcon className="mt-0.5 size-4 shrink-0" />
        <span className="min-w-0 break-words">{error}</span>
      </p>
    );
  }
  if (loading && !preview) {
    return (
      <p className="flex items-center gap-2 border border-line bg-panel-raised px-3 py-2.5 text-[13px] text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" /> Reading the source…
      </p>
    );
  }
  if (!preview) {
    return null;
  }
  const keys = Object.keys(preview.metadata).filter((k) => k !== "path");
  return (
    <div className="flex flex-col gap-4">
      <p
        className={cn(
          "flex flex-wrap items-center gap-2.5 border border-line bg-panel-raised px-3 py-2.5 text-[13px]",
          preview.counts.listed ? "" : "text-bad"
        )}
      >
        {loading ? (
          <Loader2Icon className="size-4 shrink-0 animate-spin" />
        ) : preview.counts.listed ? (
          <CheckIcon className="size-4 shrink-0 text-good" />
        ) : (
          <AlertCircleIcon className="size-4 shrink-0" />
        )}
        <span>
          {preview.counts.listed ? (
            <>
              {preview.detected ? (
                <StatusPill className="mr-1" tone="good">
                  {preview.detected}
                </StatusPill>
              ) : null}
              {preview.counts.complete === false ? "At least " : ""}
              {plural(preview.counts.listed, "video")},{" "}
              {formatDuration(preview.estimate.duration_s)} of footage
              {preview.counts.complete === false
                ? ". The preview stopped counting here; the import lists every video."
                : "."}
            </>
          ) : (
            "No videos found here. Check the path and the file pattern."
          )}
        </span>
      </p>

      {lerobot ? (
        <div className="flex flex-wrap gap-5">
          <Field
            className="flex-[1_1_180px]"
            hint={episodesHint(episodes)}
            label="Episode numbers"
          >
            <input
              className={INPUT}
              onChange={(e) => setEpisodes(e.target.value)}
              placeholder="All"
              value={episodes}
            />
          </Field>
          {allCams.length > 1 ? (
            <fieldset className="flex min-w-0 flex-[1_1_180px] flex-col gap-1.5">
              <legend className="pb-1.5 font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
                Cameras
              </legend>
              {allCams.map((c) => (
                <label
                  className="flex min-h-7 items-center gap-2 text-[13px]"
                  key={c}
                >
                  <Checkbox
                    checked={(cameras ?? allCams).includes(c)}
                    onCheckedChange={() =>
                      setCameras(toggle(cameras, allCams, c))
                    }
                  />
                  {c}
                </label>
              ))}
            </fieldset>
          ) : null}
          {allTasks.length > 1 ? (
            <fieldset className="flex min-w-0 flex-[2_1_240px] flex-col gap-1.5">
              <legend className="pb-1.5 font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
                Tasks
              </legend>
              <div className="flex max-h-40 flex-col overflow-y-auto">
                {allTasks.map((t) => (
                  <label
                    className="flex min-h-7 items-center gap-2 text-[13px]"
                    key={t}
                  >
                    <Checkbox
                      checked={(tasks ?? allTasks).includes(t)}
                      onCheckedChange={() =>
                        setTasks(toggle(tasks, allTasks, t))
                      }
                    />
                    <span className="truncate">{t}</span>
                  </label>
                ))}
              </div>
            </fieldset>
          ) : null}
        </div>
      ) : null}

      {keys.length && !hideFields ? (
        <div className="flex flex-col gap-1.5">
          <span className="font-ds-mono text-[11px] text-muted-foreground uppercase tracking-[0.08em]">
            Metadata kept on every video
          </span>
          <div className="flex flex-wrap gap-1.5">
            {keys.map((k) => (
              <Chip key={k}>{k}</Chip>
            ))}
          </div>
          <span className="text-muted-foreground text-xs">
            These become search filters
            {keys.includes("camera")
              ? ", and let search fold camera views of one episode into one result"
              : ""}
            .
          </span>
        </div>
      ) : null}
    </div>
  );
}

function RecipeRows({
  recipe,
  patch,
  caps,
  examples,
}: {
  recipe: IndexRecipe;
  patch: (p: Partial<IndexRecipe>) => void;
  caps?: IndexCapabilities;
  examples?: Record<string, unknown>[];
}) {
  const seg = caps?.segmenters.find((s) => s.id === recipe.segmenter);
  const glm = recipe.segmenter === "tempora_glm";
  const modelCuts =
    recipe.segmenter === "vlm" || recipe.segmenter === "tempora_modal" || glm;
  return (
    <div className="flex flex-col border border-line">
      <Stage hint="Where each moment starts and ends." name="Segment">
        <Select
          onValueChange={(v) =>
            // The task line and votes belong to Tempora on GLM, the only
            // segmenter that shows them: a choice made there must not follow
            // the collection to a segmenter where it cannot be seen.
            patch({
              segmenter: v as Segmenter,
              ...(v === "tempora_glm"
                ? {}
                : {
                    segment_return: undefined,
                    segment_task: undefined,
                    segment_task_fields: undefined,
                    segment_votes: undefined,
                  }),
            })
          }
          value={recipe.segmenter}
        >
          <SelectTrigger
            aria-label="Segmenter"
            className="h-[38px]! w-full rounded-md border-line-strong bg-background"
          >
            <SelectValue placeholder="Segmenter" />
          </SelectTrigger>
          <SelectContent>
            {(caps?.segmenters ?? []).map((s) => (
              <SelectItem disabled={!s.available} key={s.id} value={s.id}>
                {SEGMENTER_NAMES[s.id]}
                {s.available ? "" : " (not configured)"}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {glm ? (
          <>
            <span className="text-muted-foreground text-xs">
              Uses the instruction the model was trained with.
            </span>
            <label className="flex flex-col gap-1 text-muted-foreground text-xs">
              Task line (one sentence on what the video shows)
              <Select
                onValueChange={(v) => patch({ segment_task: v as SegmentTask })}
                value={recipe.segment_task ?? seg?.default_task ?? "auto"}
              >
                <SelectTrigger
                  aria-label="Task line"
                  className="h-[38px]! w-full rounded-md border-line-strong bg-background text-[13px] text-foreground"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="auto">
                    The video&apos;s own, else written from its frames
                  </SelectItem>
                  <SelectItem value="metadata">
                    The video&apos;s own, if it has one
                  </SelectItem>
                  <SelectItem value="off">None</SelectItem>
                </SelectContent>
              </Select>
            </label>
            {(recipe.segment_task ?? seg?.default_task) !== "off" ? (
              <TaskFieldsPicker
                examples={examples ?? []}
                onChange={(fields) => patch({ segment_task_fields: fields })}
                value={recipe.segment_task_fields ?? null}
              />
            ) : null}
            <label className="flex min-h-8 items-center gap-2 text-[13px]">
              <Checkbox
                checked={recipe.segment_votes === 3}
                onCheckedChange={(v) =>
                  patch({ segment_votes: v === true ? 3 : 1 })
                }
              />
              Ask three times and vote (more accurate, three times the cost)
            </label>
            <label className="flex min-h-8 items-center gap-2 text-[13px]">
              <Checkbox
                checked={recipe.segment_return !== false}
                onCheckedChange={(v) => patch({ segment_return: v === true })}
              />
              Make a robot arm&apos;s return to rest its own segment
            </label>
          </>
        ) : null}
        {modelCuts && !glm ? (
          <>
            <label className="flex flex-col gap-1 text-muted-foreground text-xs">
              Instruction (the default is shown; edit to override)
              <textarea
                className={cn(INPUT, "h-auto py-2 text-[13px] text-foreground")}
                onChange={(e) =>
                  patch({ segment_instruction: e.target.value || null })
                }
                rows={3}
                value={
                  recipe.segment_instruction ?? caps?.default_instruction ?? ""
                }
              />
            </label>
            <label className="flex min-h-8 items-center gap-2 text-[13px]">
              <Checkbox
                checked={Boolean(recipe.segment_thinking)}
                onCheckedChange={(v) => patch({ segment_thinking: v === true })}
              />
              Let the model think before answering (slower)
            </label>
          </>
        ) : null}
        {seg && !seg.available && seg.reason ? (
          <span className="text-bad text-xs">{seg.reason}</span>
        ) : null}
      </Stage>
      <Stage hint="A label and description per segment." name="Caption">
        <span className="flex min-h-10 items-center text-[13px] text-foreground/80">
          {modelCuts
            ? "Provided by the segmenter, so no caption model runs (gaps it leaves are captioned)."
            : `Caption model${caps?.caption.model ? `: ${caps.caption.model}` : ""}.`}
        </span>
      </Stage>
      <Stage hint="Speech with word timings." name="Transcribe">
        <Select
          disabled={!caps?.transcribe.available}
          onValueChange={(v) => patch({ transcribe: v === "on" })}
          value={recipe.transcribe ? "on" : "off"}
        >
          <SelectTrigger
            aria-label="Transcription"
            className="h-[38px]! w-full rounded-md border-line-strong bg-background"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="on">On (skips videos without audio)</SelectItem>
            <SelectItem value="off">Off</SelectItem>
          </SelectContent>
        </Select>
        {caps && !caps.transcribe.available ? (
          <span className="text-muted-foreground text-xs">
            No speech-to-text model is configured on the engine.
          </span>
        ) : null}
      </Stage>
      <Stage hint="What meaning search matches against." name="Embed">
        <span className="flex min-h-[38px] items-center rounded-md border border-line bg-panel-raised px-3 font-ds-mono text-[12.5px]">
          {caps
            ? `${caps.embedding.model} · ${caps.embedding.dimensions} dims`
            : "…"}
        </span>
        <ToggleGroup
          aria-label="Embedding input"
          className="w-full"
          onValueChange={(v) =>
            v ? patch({ embedding_input: v as "frames" | "text" }) : null
          }
          type="single"
          value={recipe.embedding_input ?? "frames"}
        >
          <ToggleGroupItem
            disabled={caps ? !caps.embedding.takes_images : false}
            value="frames"
          >
            Frames + caption
          </ToggleGroupItem>
          <ToggleGroupItem value="text">Caption only</ToggleGroupItem>
        </ToggleGroup>
        <span className="text-muted-foreground text-xs">
          Caption only costs far less. Frames help when captions miss visual
          detail. The model is set on the engine.
        </span>
      </Stage>
    </div>
  );
}

function Stage({
  name,
  hint,
  children,
}: {
  name: string;
  hint: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-wrap gap-x-5 gap-y-2 border-line border-t px-4 py-4 first:border-t-0">
      <div className="flex-[1_1_180px]">
        <Eyebrow className="text-foreground">{name}</Eyebrow>
        <div className="mt-1 text-muted-foreground text-xs">{hint}</div>
      </div>
      <div className="flex min-w-0 flex-[2_1_300px] flex-col gap-2">
        {children}
      </div>
    </div>
  );
}

function Advanced({
  recipe,
  patch,
}: {
  recipe: IndexRecipe;
  patch: (p: Partial<IndexRecipe>) => void;
}) {
  const fixedLike =
    recipe.segmenter === "fixed" || recipe.segmenter === "shots";
  return (
    <div className="flex flex-wrap gap-4">
      {fixedLike ? (
        <Field
          className="flex-[1_1_180px]"
          hint={
            recipe.segmenter === "shots"
              ? "Longest shot before it is cut"
              : "Length of each segment"
          }
          label="Segment length (s)"
        >
          <input
            className={INPUT}
            inputMode="numeric"
            min={5}
            onChange={(e) =>
              patch({ segment_seconds: Number(e.target.value) || 45 })
            }
            type="number"
            value={recipe.segment_seconds ?? 45}
          />
        </Field>
      ) : null}
      <Field
        className="flex-[1_1_180px]"
        hint="Longer segments are split. Empty for no limit."
        label="Longest segment (s)"
      >
        <input
          className={INPUT}
          inputMode="numeric"
          min={5}
          onChange={(e) =>
            patch({
              segment_max_seconds: e.target.value
                ? Number(e.target.value)
                : null,
            })
          }
          placeholder="No limit"
          type="number"
          value={recipe.segment_max_seconds ?? ""}
        />
      </Field>
    </div>
  );
}
