// Where a new collection's videos come from, and how each source turns into an
// engine request: a connector URI for bulk imports, or files / YouTube links
// that are added one by one.

export type SourceKind = "upload" | "youtube" | "hf" | "bucket" | "folder";

export const SOURCES: { id: SourceKind; label: string; hint: string }[] = [
  { hint: "Files from this computer", id: "upload", label: "Upload" },
  { hint: "Links, one per line", id: "youtube", label: "YouTube" },
  { hint: "Dataset, LeRobot aware", id: "hf", label: "Hugging Face" },
  { hint: "Bucket and prefix", id: "bucket", label: "S3 or R2" },
  { hint: "A path on the engine host", id: "folder", label: "Server folder" },
];

// "owner/name", a huggingface.co URL or an hf:// URI -> hf://datasets/owner/name.
export function hfUri(input: string): string | null {
  const s = input.trim();
  if (!s) {
    return null;
  }
  if (s.startsWith("hf://")) {
    return s;
  }
  const m =
    /huggingface\.co\/datasets\/([^/\s?#]+\/[^/\s?#]+)/.exec(s) ??
    /^([\w.-]+\/[\w.-]+)$/.exec(s);
  return m ? `hf://datasets/${m[1]}` : null;
}

export function bucketUri(input: string): string | null {
  const s = input.trim();
  return /^(s3|r2|gs):\/\/[^/\s]+/.test(s) ? s : null;
}

export function folderUri(input: string): string | null {
  const s = input.trim();
  if (s.startsWith("file://")) {
    return s;
  }
  return s.startsWith("/") ? `file://${s}` : null;
}

export function youtubeLinks(text: string): string[] {
  return text
    .split(/\s+/)
    .map((x) => x.trim())
    .filter((x) =>
      /^https?:\/\/(www\.|m\.)?(youtube\.com|youtu\.be)\//.test(x)
    );
}

// "0-49, 120, 200-210" -> [0..49, 120, 200..210]; empty -> null (all episodes).
export function parseEpisodes(text: string): number[] | null {
  const parts = text
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);
  if (parts.length === 0) {
    return null;
  }
  const out = new Set<number>();
  for (const p of parts) {
    const m = /^(\d+)(?:\s*-\s*(\d+))?$/.exec(p);
    if (!m) {
      return null;
    }
    const a = Number(m[1]);
    const b = m[2] ? Number(m[2]) : a;
    for (
      let i = Math.min(a, b);
      i <= Math.max(a, b) && out.size < 100_000;
      i++
    ) {
      out.add(i);
    }
  }
  return [...out];
}

// A local file's duration, read by the browser without uploading it.
export function fileDuration(file: File): Promise<number | null> {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(file);
    const v = document.createElement("video");
    const done = (d: number | null) => {
      URL.revokeObjectURL(url);
      resolve(d);
    };
    v.preload = "metadata";
    v.onloadedmetadata = () =>
      done(Number.isFinite(v.duration) ? v.duration : null);
    v.onerror = () => done(null);
    v.src = url;
  });
}

// Uploads one file into a collection through the Studio's streaming upload
// route, reporting progress (0..1). `metadata` becomes the video's metadata,
// as an import's fields do (filters, search, the agent's context).
export function uploadFile(
  file: File,
  collectionId: string,
  onProgress: (fraction: number) => void,
  metadata?: Record<string, string | number | boolean> | null
): Promise<void> {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    form.append("collection_id", collectionId);
    if (metadata && Object.keys(metadata).length) {
      form.append("metadata", JSON.stringify(metadata));
    }
    form.append("file", file, file.name);
    const xhr = new XMLHttpRequest();
    xhr.open(
      "POST",
      `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/ambient/files`
    );
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) {
        onProgress(e.loaded / e.total);
      }
    };
    xhr.onload = () =>
      xhr.status < 300
        ? resolve()
        : reject(
            new Error(
              `${file.name}: upload failed (${xhr.status}) ${xhr.responseText.slice(0, 200)}`
            )
          );
    xhr.onerror = () => reject(new Error(`${file.name}: upload failed`));
    xhr.send(form);
  });
}

export async function importYouTubeLink(url: string, collectionId: string) {
  const res = await fetch(
    `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/api/ambient/files/import`,
    {
      body: JSON.stringify({ collectionId, url }),
      headers: { "content-type": "application/json" },
      method: "POST",
    }
  );
  if (!res.ok) {
    const d = await res.json().catch(() => null);
    throw new Error(`${url}: ${d?.error ?? res.status}`);
  }
}
