// A results page: moments an agent picked, under groups it named, kept so a
// person can open them by link. This file checks what an agent sends and is
// free of server-only imports, so the page that shows it can share the types.

export const RESULT_LIMITS = {
  groups: 20,
  moments: 200,
  name: 80,
  note: 500,
  summary: 2000,
  title: 120,
} as const;

export type ResultMoment = {
  // From the index when the page was saved, not from the agent.
  caption?: string;
  end: number;
  label?: string;
  momentId: string;
  // The agent's own words about this moment.
  note?: string;
  start: number;
  videoId: string;
};

export type ResultGroup = {
  moments: ResultMoment[];
  name: string;
  note?: string;
};

// A collection the moments come from, with what it asks to be credited as.
export type ResultSource = {
  attribution?: string;
  id: string;
  licence?: string;
  name: string;
};

export type ResultContent = {
  groups: ResultGroup[];
  sources: ResultSource[];
  summary?: string;
};

export type ResultDraft = {
  groups: ResultGroup[];
  summary?: string;
  title: string;
};

const MOMENT_RE = /^(.+)@(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)$/;
const PAGE_ID_RE = /^[A-Za-z0-9_-]{16,32}$/;

const str = (v: unknown): string => (typeof v === "string" ? v.trim() : "");

// A page id, from the bare id or from the page's link.
export function parsePageId(v: unknown): string | null {
  const s = str(v);
  const id = s.includes("/") ? (s.split(/[?#]/)[0].split("/").pop() ?? "") : s;
  return PAGE_ID_RE.test(id) ? id : null;
}

function tooLong(what: string, value: string, max: number): string | null {
  return value.length > max
    ? `${what} is too long (${value.length} characters; at most ${max}).`
    : null;
}

function parseMoment(
  raw: unknown,
  where: string
): { moment: ResultMoment } | { problem: string } {
  // A moment may be given as its id alone.
  const o = (typeof raw === "string" ? { moment_id: raw } : (raw ?? {})) as {
    moment_id?: unknown;
    note?: unknown;
  };
  const momentId = str(o.moment_id);
  const m = MOMENT_RE.exec(momentId);
  if (!(m && Number(m[3]) > Number(m[2]))) {
    return {
      problem: `${where}: "${momentId.slice(0, 80)}" is not a moment id. A moment id looks like "<video_id>@<start>-<end>" (seconds), as search_moments returns them.`,
    };
  }
  const note = str(o.note);
  const long = tooLong(`${where}: the note`, note, RESULT_LIMITS.note);
  if (long) {
    return { problem: long };
  }
  return {
    moment: {
      end: Number(m[3]),
      momentId,
      note: note || undefined,
      start: Number(m[2]),
      videoId: m[1],
    },
  };
}

function parseGroup(
  raw: unknown,
  index: number
): { group: ResultGroup } | { problem: string } {
  const o = (raw ?? {}) as {
    moments?: unknown;
    name?: unknown;
    note?: unknown;
  };
  const where = `Group ${index + 1}`;
  const name = str(o.name);
  if (!name) {
    return { problem: `${where} needs a name.` };
  }
  const note = str(o.note);
  const long =
    tooLong(`${where}: the name`, name, RESULT_LIMITS.name) ??
    tooLong(`${where}: the note`, note, RESULT_LIMITS.note);
  if (long) {
    return { problem: long };
  }
  if (!(Array.isArray(o.moments) && o.moments.length)) {
    return { problem: `${where} ("${name}") has no moments.` };
  }
  const moments: ResultMoment[] = [];
  for (const [i, item] of o.moments.entries()) {
    const parsed = parseMoment(item, `${where}, moment ${i + 1}`);
    if ("problem" in parsed) {
      return parsed;
    }
    moments.push(parsed.moment);
  }
  return { group: { moments, name, note: note || undefined } };
}

// What an agent sent to share_results, checked. Nothing here knows whether the
// moments exist: that is asked of the engine afterwards.
export function parseResults(
  args: Record<string, unknown>
): { draft: ResultDraft } | { problem: string } {
  const title = str(args.title);
  const summary = str(args.summary);
  if (!title) {
    return { problem: "Give the page a title." };
  }
  const long =
    tooLong("The title", title, RESULT_LIMITS.title) ??
    tooLong("The summary", summary, RESULT_LIMITS.summary);
  if (long) {
    return { problem: long };
  }
  if (!(Array.isArray(args.groups) && args.groups.length)) {
    return {
      problem:
        "Give at least one group: { name, moments: [{ moment_id, note }] }.",
    };
  }
  if (args.groups.length > RESULT_LIMITS.groups) {
    return {
      problem: `A page holds at most ${RESULT_LIMITS.groups} groups; you sent ${args.groups.length}.`,
    };
  }
  const groups: ResultGroup[] = [];
  let count = 0;
  for (const [i, raw] of args.groups.entries()) {
    const parsed = parseGroup(raw, i);
    if ("problem" in parsed) {
      return parsed;
    }
    count += parsed.group.moments.length;
    groups.push(parsed.group);
  }
  if (count > RESULT_LIMITS.moments) {
    return {
      problem: `A page holds at most ${RESULT_LIMITS.moments} moments; you sent ${count}. Keep the best, or split it into two pages.`,
    };
  }
  return { draft: { groups, summary: summary || undefined, title } };
}

export const momentCount = (groups: ResultGroup[]): number =>
  groups.reduce((n, g) => n + g.moments.length, 0);
