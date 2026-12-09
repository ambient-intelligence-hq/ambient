// "Request a dataset": what the form may send, checked the same way in the
// browser and on the server.
export const REQUEST_LIMITS = { name: 120, reason: 1000, url: 500 } as const;
export const REQUESTS_PER_DAY = 5;

export type DatasetRequestInput = { name: string; reason: string; url: string };

export function parseDatasetRequest(
  body: unknown
): { ok: true; value: DatasetRequestInput } | { error: string; ok: false } {
  const b = (body ?? {}) as Record<string, unknown>;
  const text = (v: unknown) => (typeof v === "string" ? v.trim() : "");
  const value = {
    name: text(b.name),
    reason: text(b.reason),
    url: text(b.url),
  };
  if (!value.name) {
    return { error: "Give the dataset a name.", ok: false };
  }
  for (const key of ["name", "url", "reason"] as const) {
    if (value[key].length > REQUEST_LIMITS[key]) {
      return {
        error: `The ${key} is too long (at most ${REQUEST_LIMITS[key]} characters).`,
        ok: false,
      };
    }
  }
  if (value.url && !/^https?:\/\/[^\s]+$/i.test(value.url)) {
    return {
      error: "The link must start with https:// or http://.",
      ok: false,
    };
  }
  return { ok: true, value };
}
