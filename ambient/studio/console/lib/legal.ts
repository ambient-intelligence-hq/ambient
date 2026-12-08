import { accessMode } from "./access";

// The pages anyone may read without signing in, whatever the access mode.
export const LEGAL_PAGES = [
  { href: "/terms", label: "Terms" },
  { href: "/privacy", label: "Privacy" },
  { href: "/attributions", label: "Attributions" },
] as const;

export function isLegalPage(pathname: string): boolean {
  return LEGAL_PAGES.some((p) => p.href === pathname);
}

// Whether to link to them from every page. On for a GitHub sign-in install
// (many users), off for a private one; STUDIO_LEGAL_PAGES=1 or 0 overrides.
export function legalLinksOn(): boolean {
  const flag = process.env.STUDIO_LEGAL_PAGES;
  if (flag === "1" || flag === "0") {
    return flag === "1";
  }
  return accessMode() === "github";
}

// Who runs this Studio and how to reach them, as the legal pages state it.
export function operator(): { contact: string | null; name: string } {
  const name = (process.env.STUDIO_OPERATOR_NAME ?? "").trim();
  const contact = (process.env.STUDIO_CONTACT_EMAIL ?? "").trim();
  return {
    contact: /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(contact) ? contact : null,
    name: name || "the operator of this site",
  };
}
