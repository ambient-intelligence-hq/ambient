// Feedback on a results page, added up. Free of server-only imports.

export type FeedbackRow = {
  comment: string | null;
  itemId: string;
  userId: string;
  verdict: string;
};

export type FeedbackTally = {
  // item id -> verdict -> how many people.
  counts: Record<string, Record<string, number>>;
  // item id -> what the person asking said.
  mine: Record<string, string>;
};

export function tally(rows: FeedbackRow[], viewerId?: string): FeedbackTally {
  const counts: FeedbackTally["counts"] = {};
  const mine: FeedbackTally["mine"] = {};
  for (const r of rows) {
    const item = counts[r.itemId] ?? {};
    item[r.verdict] = (item[r.verdict] ?? 0) + 1;
    counts[r.itemId] = item;
    if (viewerId && r.userId === viewerId) {
      mine[r.itemId] = r.verdict;
    }
  }
  return { counts, mine };
}
