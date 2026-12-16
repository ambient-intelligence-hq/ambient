// A results page: moments an agent picked, under groups it named, kept so a
// person can open them by link. This file checks what an agent sends and is
// free of server-only imports, so the page that shows it can share the types.

export const RESULT_LIMITS = {
  data: 100_000,
  groups: 20,
  html: 200_000,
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

// A page the agent designed itself: its own HTML, and JSON it wants to read
// back when the page runs. The HTML is only ever shown inside a sealed frame
// (lib/results/frame.ts), never as part of the Studio's own page.
export type AgentPage = {
  data?: unknown;
  html: string;
};

export type ResultContent = {
  groups: ResultGroup[];
  page?: AgentPage;
  sources: ResultSource[];
  summary?: string;
};

export type ResultDraft = {
  groups: ResultGroup[];
  page?: AgentPage;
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

function parsePage(
  args: Record<string, unknown>
): { page?: AgentPage } | { problem: string } {
  if (args.html === undefined || args.html === null || args.html === "") {
    return args.data === undefined || args.data === null
      ? {}
      : { problem: "data is read by your own page: send html with it." };
  }
  if (typeof args.html !== "string") {
    return { problem: "html must be a string of HTML." };
  }
  const long = tooLong("The html", args.html, RESULT_LIMITS.html);
  if (long) {
    return { problem: long };
  }
  if (args.data === undefined || args.data === null) {
    return { page: { html: args.html } };
  }
  const size = JSON.stringify(args.data)?.length ?? 0;
  if (size > RESULT_LIMITS.data) {
    return {
      problem: `data is too large (${size} characters as JSON; at most ${RESULT_LIMITS.data}).`,
    };
  }
  return { page: { data: args.data, html: args.html } };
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
  const page = parsePage(args);
  if ("problem" in page) {
    return page;
  }
  return {
    draft: { groups, page: page.page, summary: summary || undefined, title },
  };
}

export const momentCount = (groups: ResultGroup[]): number =>
  groups.reduce((n, g) => n + g.moments.length, 0);

// ---- feedback people leave on a page ----------------------------------------
export const FEEDBACK_LIMITS = { comment: 1000, itemId: 200 } as const;
const VERDICT_RE = /^[a-z0-9_-]{1,32}$/;

export type FeedbackDraft = {
  comment?: string;
  itemId: string;
  verdict: string;
};

// What a page sent through the bridge, checked. The item is whatever the page
// calls it (usually a moment id); the verdict is a short word the page picks.
export function parseFeedback(
  raw: unknown
): { feedback: FeedbackDraft } | { problem: string } {
  const o = (raw ?? {}) as Record<string, unknown>;
  const itemId = str(o.itemId);
  const verdict = str(o.verdict).toLowerCase();
  const comment = str(o.comment);
  if (!itemId || itemId.length > FEEDBACK_LIMITS.itemId) {
    return { problem: "feedback needs the id of the item it is about." };
  }
  if (!VERDICT_RE.test(verdict)) {
    return {
      problem:
        'the verdict is a short word such as "agree" (letters, digits, - and _).',
    };
  }
  if (comment.length > FEEDBACK_LIMITS.comment) {
    return { problem: "the comment is too long." };
  }
  return { feedback: { comment: comment || undefined, itemId, verdict } };
}
