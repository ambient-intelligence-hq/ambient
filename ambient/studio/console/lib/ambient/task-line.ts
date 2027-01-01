// The task line a segmenter gets, made of a video's metadata fields. Mirrors
// `task_line.from_metadata` in the engine, so the form shows the exact line.

// Instructions often end with a note about filming ("Record with your phone
// turned sideways"): not part of the task.
const FILMING =
  /^(record|film|keep (the|your) (phone|camera)|hold (the|your) (phone|camera)|make sure (the|your) (phone|camera)|mount (the|your) (phone|camera))\b/i;
const SENTENCE = /(?<=[.!?])\s+/;
const WHITESPACE = /\s+/g;
const TRAILING = /[.:; ]+$/;
const TRAILING_DOT = /\.$/;

function fieldText(value: unknown): string | null {
  const raw = Array.isArray(value)
    ? value.find((v) => typeof v === "string" && v.trim())
    : value;
  if (typeof raw !== "string") {
    return null;
  }
  let sentences = raw.replace(WHITESPACE, " ").trim().split(SENTENCE);
  sentences = sentences.filter(Boolean);
  if (sentences.length > 1) {
    sentences = sentences.filter((s) => !FILMING.test(s));
  }
  return sentences.join(" ").trim() || null;
}

const key = (s: string) => s.toLowerCase().replace(TRAILING_DOT, "");

export function taskLine(
  meta: Record<string, unknown>,
  fields: string[]
): string | null {
  const parts: string[] = [];
  for (const f of fields) {
    const text = fieldText(meta[f]);
    if (text && !parts.some((p) => key(p) === key(text))) {
      parts.push(text);
    }
  }
  if (parts.length === 0) {
    return null;
  }
  const [head, ...others] = parts;
  let rest = others.join(" ");
  if (!rest) {
    return head;
  }
  if (
    rest.length > 1 &&
    rest[0] === rest[0].toUpperCase() &&
    rest[0] !== rest[0].toLowerCase() &&
    rest[1] === rest[1].toLowerCase() &&
    rest[1] !== rest[1].toUpperCase()
  ) {
    rest = rest[0].toLowerCase() + rest.slice(1);
  }
  return `${head.replace(TRAILING, "")}: ${rest}`;
}

// Metadata every video has that says nothing about the task.
const NOT_TASK = new Set(["dataset", "camera", "split", "episode_index"]);

// How likely a field is to describe the task: the task first, then fields
// named like instructions or a title, then the rest.
const TASK_LIKE = /instruction|description|task|title|goal|prompt/i;
const rank = (f: string) => {
  if (f === "task") {
    return 0;
  }
  return TASK_LIKE.test(f) ? 1 : 2;
};

// The text fields the examples carry, the most task-like first.
export function textFields(examples: Record<string, unknown>[]): string[] {
  const seen = new Set<string>();
  for (const e of examples) {
    for (const [k, v] of Object.entries(e)) {
      if (!NOT_TASK.has(k) && typeof v === "string" && v.trim()) {
        seen.add(k);
      }
    }
  }
  return [...seen].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
}
