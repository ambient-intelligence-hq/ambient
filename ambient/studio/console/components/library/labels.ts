import type {
  Collection,
  IndexRecipe,
  Segmenter,
} from "@/lib/ambient/index-types";

// Plain-language names for recipe settings, shared by the Library pages.

const SEGMENTER_LABELS: Record<Segmenter, string> = {
  fixed: "Fixed-length segments",
  shots: "Shot cuts",
  tempora_glm: "Tempora (GLM) segments",
  tempora_modal: "Tempora segments",
  vlm: "Vision-model segments",
};

export function segmenterLabel(recipe: IndexRecipe): string {
  if (recipe.segmenter === "fixed" && recipe.segment_seconds) {
    return `Fixed ${Math.round(recipe.segment_seconds)} s segments`;
  }
  return (
    SEGMENTER_LABELS[recipe.segmenter ?? "fixed"] ?? String(recipe.segmenter)
  );
}

export function embeddingLabel(recipe: IndexRecipe): string {
  return recipe.embedding_input === "text"
    ? "Caption embedding"
    : "Frames + caption embedding";
}

export function recipeChips(recipe: IndexRecipe): string[] {
  const chips = [segmenterLabel(recipe), embeddingLabel(recipe)];
  if (recipe.transcribe) {
    chips.push("Speech transcript");
  }
  return chips;
}

export type CollectionState =
  | { kind: "empty" }
  | { kind: "indexing"; done: number; total: number }
  | { kind: "failed"; failed: number; total: number }
  | { kind: "ready"; total: number };

export function collectionState(c: Collection): CollectionState {
  const { files, indexed, failed, pending } = c.counts;
  if (files === 0) {
    return { kind: "empty" };
  }
  if (pending > 0) {
    return { done: indexed + failed, kind: "indexing", total: files };
  }
  if (failed > 0) {
    return { failed, kind: "failed", total: files };
  }
  return { kind: "ready", total: files };
}

export function formatDuration(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) {
    return "—";
  }
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.round(seconds % 60);
  if (h > 0) {
    return `${h} h ${m} min`;
  }
  if (m > 0) {
    return `${m} min${s && m < 10 ? ` ${s} s` : ""}`;
  }
  return `${s} s`;
}

export const plural = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString()} ${n === 1 ? one : many}`;

const SCHEME_LABELS: Record<string, string> = {
  file: "a server folder",
  gs: "Google Cloud Storage",
  hf: "Hugging Face",
  lerobot: "a local LeRobot dataset",
  r2: "R2",
  s3: "S3",
};

// Where a collection's videos came from, for its card ("from Hugging Face").
// Videos without an import record were uploaded or imported from YouTube.
export function sourceLabel(importUris: string[], files: number): string {
  const kinds = [
    ...new Set(
      importUris.map((uri) => {
        const scheme = uri.split("://")[0]?.toLowerCase() ?? "";
        return SCHEME_LABELS[scheme] ?? scheme;
      })
    ),
  ];
  if (kinds.length === 0) {
    return files > 0 ? "uploads and YouTube" : "";
  }
  return `from ${kinds.join(" and ")}`;
}

// One import's source for the imports table: the kind plus a short name
// ("Hugging Face · owner/dataset", "LeRobot folder · data").
export function importSource(uri: string): string {
  const [scheme, rest = ""] = uri.split("://");
  const parts = rest.split("/").filter(Boolean);
  switch (scheme?.toLowerCase()) {
    case "hf":
      return `Hugging Face · ${parts.slice(1, 3).join("/") || rest}`;
    case "lerobot":
      return `LeRobot folder · ${parts.at(-1) ?? rest}`;
    case "file":
      return `Server folder · ${parts.at(-1) ?? rest}`;
    case "s3":
    case "r2":
    case "gs":
      return `${scheme.toUpperCase()} · ${parts.slice(0, 2).join("/")}`;
    default:
      return uri;
  }
}

// "41 h", "2.5 h" or "38 min": how much video a collection holds.
export function fmtHours(seconds: number | null | undefined): string {
  const s = Math.max(0, seconds ?? 0);
  if (s < 3600) {
    return `${Math.max(1, Math.round(s / 60))} min`;
  }
  const h = s / 3600;
  return `${h < 10 ? h.toFixed(1).replace(/\.0$/, "") : Math.round(h).toLocaleString()} h`;
}

// A new chat about a collection with the question typed in, ready to send.
export const askHref = (collectionId: string, question: string) =>
  `/?collection=${encodeURIComponent(collectionId)}&ask=${encodeURIComponent(question)}`;
