// Who may open a results page. The person whose agent saved it decides; an
// agent cannot. Free of server-only imports.

export const VISIBILITIES = ["private", "members", "link"] as const;
export type Visibility = (typeof VISIBILITIES)[number];

// What a page an agent has just saved starts as.
export const NEW_PAGE_VISIBILITY: Visibility = "private";

export const VISIBILITY_LABELS: Record<Visibility, string> = {
  link: "Anyone with the link",
  members: "Signed-in people with the link",
  private: "Only me",
};

export const parseVisibility = (v: unknown): Visibility | null =>
  (VISIBILITIES as readonly unknown[]).includes(v) ? (v as Visibility) : null;

// Whether this viewer may open the page: "yes", "sign_in" (they might, once
// signed in) or "no". An admin may open any page, since admins can delete any.
export function canOpen(
  page: { userId: string; visibility: string },
  viewer: { id: string; role?: string } | null
): "no" | "sign_in" | "yes" {
  // Anything unrecognised is treated as the tightest setting.
  const visibility = parseVisibility(page.visibility) ?? "private";
  if (visibility === "link") {
    return "yes";
  }
  if (!viewer) {
    return "sign_in";
  }
  if (visibility === "members") {
    return "yes";
  }
  return viewer.id === page.userId || viewer.role === "admin" ? "yes" : "no";
}
